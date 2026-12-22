"""对外集成接口自检（纯 assert、不连库、不调外部服务）。

覆盖：API Key 校验（未开启/空/错/对，含多 Key）、统一信封与错误码、
红外结果映射（fail-closed）与上传校验清理、任务对外字段（不暴露内部文件路径）、
报告产物地址改写（不暴露会话级地址）与参数校验。
跑法：`python -m service.infrared_quality.tests.test_integration_api`
"""

import asyncio
import io
import json
import logging
import os
import tempfile
from datetime import datetime

from starlette.datastructures import Headers, UploadFile
from starlette.requests import Request
from starlette.responses import JSONResponse

from api.v1.integrations import common, infrared, reports
from config.settings import settings
from middleware.auth_middleware import AuthMiddleware
from service.infrared_quality import integration_jobs, verdict


def _body(resp) -> dict:
  return json.loads(resp.body)


def _request(path: str, headers: dict | None = None) -> Request:
  raw = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
  return Request({
    'type': 'http', 'http_version': '1.1', 'method': 'GET', 'scheme': 'http',
    'path': path, 'raw_path': path.encode(), 'query_string': b'',
    'headers': raw, 'client': ('127.0.0.1', 12345), 'server': ('test', 80),
  })


async def _call_middleware(path: str, headers: dict | None):
  mw = AuthMiddleware(app=lambda scope, receive, send: None)

  async def call_next(req):
    return JSONResponse({'ok': True, 'data': 'passed'})

  resp = await mw.dispatch(_request(path, headers), call_next)
  return resp, json.loads(resp.body)


def test_api_key_validation():
  orig_enabled = settings.INTEGRATION_API_ENABLED
  orig_keys = settings.INTEGRATION_API_KEYS
  path = '/api/v1/integrations/reports/presets'
  try:
    settings.INTEGRATION_API_ENABLED = False
    resp, body = asyncio.run(_call_middleware(path, {'X-API-Key': 'k1'}))
    assert resp.status_code == 404
    assert body == {'ok': False, 'error': {'code': 'disabled', 'message': '接口未开启'}}

    settings.INTEGRATION_API_ENABLED = True
    settings.INTEGRATION_API_KEYS = ''
    for headers in ({}, {'X-API-Key': 'k1'}):
      resp, body = asyncio.run(_call_middleware(path, headers))
      assert resp.status_code == 401, headers
      assert body['ok'] is False and body['error']['code'] == 'unauthorized'

    settings.INTEGRATION_API_KEYS = 'k1, k2'
    resp, body = asyncio.run(_call_middleware(path, {'X-API-Key': 'bad'}))
    assert resp.status_code == 401 and body['error']['code'] == 'unauthorized'
    for key in ('k1', 'k2'):
      resp, body = asyncio.run(_call_middleware(
        path, {'X-API-Key': key, 'X-Caller': 'demo'}))
      assert resp.status_code == 200 and body == {'ok': True, 'data': 'passed'}
  finally:
    settings.INTEGRATION_API_ENABLED = orig_enabled
    settings.INTEGRATION_API_KEYS = orig_keys


def test_envelope_and_error_codes():
  assert common.ok({'a': 1}) == {'ok': True, 'data': {'a': 1}}
  for code, status in common.STATUS_BY_CODE.items():
    assert common.IntegrationError(code, 'm').status == status

  async def not_found():
    raise common.IntegrationError('not_found', '没有')

  resp = asyncio.run(common.handle_errors(not_found)())
  assert resp.status_code == 404
  assert _body(resp) == {'ok': False, 'error': {'code': 'not_found', 'message': '没有'}}

  async def crash():
    raise RuntimeError('boom')

  logger = logging.getLogger('api.v1.integrations.common')
  old_disabled = logger.disabled
  logger.disabled = True
  try:
    resp = asyncio.run(common.handle_errors(crash)())
  finally:
    logger.disabled = old_disabled
  assert resp.status_code == 500 and _body(resp)['error']['code'] == 'internal'

  async def accepted():
    return JSONResponse({'ok': True, 'data': None}, status_code=202)

  assert asyncio.run(common.handle_errors(accepted)()).status_code == 202

  async def data():
    return {'x': 1}

  assert asyncio.run(common.handle_errors(data)()) == {'ok': True, 'data': {'x': 1}}


def test_result_entry_fail_closed():
  e = integration_jobs.result_entry(1, 'b.jpg', {'label': ' sharp ', 'score': '97.9%'})
  assert e == {
    'index': 1, 'filename': 'b.jpg', 'verdict': verdict.PASS,
    'confidence': '97.9%', 'label': 'sharp', 'note': '',
  }
  assert integration_jobs.result_entry(
    0, 'a.jpg', {'label': 'borderline', 'score': '50.0%'})['verdict'] == verdict.REVIEW
  assert integration_jobs.result_entry(
    0, 'a.jpg', {'label': 'defocused', 'score': '90%'})['verdict'] == verdict.BAD
  unknown = integration_jobs.result_entry(0, 'a.jpg', {'label': 'weird', 'score': None})
  assert unknown['verdict'] == verdict.FAILED and unknown['confidence'] == ''
  assert '未识别' in unknown['note']
  missing = integration_jobs.result_entry(0, 'a.jpg', None)
  assert missing['verdict'] == verdict.FAILED and missing['note'] == '无预测结果'
  errored = integration_jobs.result_entry(
    0, 'a.jpg', {'label': 'sharp', 'score': '1%', 'error': 'timeout'})
  assert errored['verdict'] == verdict.FAILED and errored['note'] == '推理异常：timeout'


def test_safe_ext():
  assert integration_jobs.safe_ext('A.JPG') == '.JPG'
  assert integration_jobs.safe_ext('photo.tar.gz') == '.gz'
  assert integration_jobs.safe_ext('') == ''
  assert integration_jobs.safe_ext('noext') == ''
  assert integration_jobs.safe_ext('bad.' + 'x' * 20) == ''


def test_pending_indices():
  assert integration_jobs.pending_indices([], 3) == [0, 1, 2]
  assert integration_jobs.pending_indices(None, 2) == [0, 1]
  assert integration_jobs.pending_indices(
    [{'index': 2}, {'index': 0}], 4) == [1, 3]
  # 乱序/重复/越界/非法元素都容错，结果升序
  noisy = [
    {'index': 1}, {'index': 1}, {'index': 5}, {'index': -1},
    {'index': '0'}, {'index': True}, {}, 'bad', None,
  ]
  assert integration_jobs.pending_indices(noisy, 3) == [0, 2]
  assert integration_jobs.pending_indices(
    [{'index': 0}, {'index': 1}], 2) == []
  assert integration_jobs.pending_indices([{'index': 0}], 0) == []


def test_public_job_hides_internal_fields():
  doc = {
    '_id': 'j1', 'status': 'running', 'file_count': 2, 'done_count': 1,
    'counts': {verdict.PASS: 1}, 'results': [{'index': 0}],
    'error': '', 'error_code': '',
    'files': [{'filename': 'a.jpg', 'stored': '/tmp/x/0000.jpg'}],
    'job_dir': '/tmp/x', 'created_at': datetime(2026, 1, 1), 'finished_at': None,
  }
  pub = integration_jobs.public_job(doc)
  assert pub['job_id'] == 'j1' and pub['done_count'] == 1
  assert pub['counts'] == {
    verdict.PASS: 1, verdict.REVIEW: 0, verdict.BAD: 0, verdict.FAILED: 0,
  }
  assert 'files' not in pub and 'job_dir' not in pub
  assert pub['created_at'] == '2026-01-01T00:00:00+00:00' and pub['finished_at'] is None


def test_save_uploads_validation_and_cleanup():
  orig_dir = settings.INFRARED_QUALITY_IMAGE_DIR
  orig_mb = settings.INTEGRATION_API_INFRARED_MAX_IMAGE_MB
  with tempfile.TemporaryDirectory() as tmp:
    settings.INFRARED_QUALITY_IMAGE_DIR = tmp
    settings.INTEGRATION_API_INFRARED_MAX_IMAGE_MB = 1
    try:
      def upload(data: bytes, name: str, ctype: str) -> UploadFile:
        return UploadFile(file=io.BytesIO(data), filename=name,
                          headers=Headers({'content-type': ctype}))

      saved = asyncio.run(infrared._save_uploads(
        'job1', [upload(b'xx', '同 名.JPG', 'image/jpeg')]))
      assert saved[0][0] == '同 名.JPG'
      assert saved[0][1].endswith(os.path.join('job1', '0000.JPG'))
      assert os.path.exists(saved[0][1])

      cases = [
        [upload(b'x', 'a.txt', 'text/plain')],
        [upload(b'', 'empty.png', 'image/png')],
        [upload(b'x' * (1024 * 1024 + 1), 'big.jpg', 'image/jpeg')],
      ]
      for idx, files in enumerate(cases):
        job_id = f'bad{idx}'
        try:
          asyncio.run(infrared._save_uploads(job_id, files))
          raise AssertionError(f'case {idx} 应报 invalid_param')
        except common.IntegrationError as e:
          assert e.code == 'invalid_param', e.code
        assert not os.path.exists(integration_jobs.job_dir(job_id))
    finally:
      settings.INFRARED_QUALITY_IMAGE_DIR = orig_dir
      settings.INTEGRATION_API_INFRARED_MAX_IMAGE_MB = orig_mb


def test_infrared_requires_enabled_and_nonempty():
  orig_enabled = settings.INFRARED_QUALITY_ENABLED
  try:
    settings.INFRARED_QUALITY_ENABLED = False
    resp = asyncio.run(infrared.create_infrared_job(files=[]))
    assert resp.status_code == 404 and _body(resp)['error']['code'] == 'disabled'
    settings.INFRARED_QUALITY_ENABLED = True
    resp = asyncio.run(infrared.create_infrared_job(files=[]))
    assert resp.status_code == 400
    assert _body(resp)['error'] == {
      'code': 'invalid_param', 'message': '至少上传 1 张图片'}
  finally:
    settings.INFRARED_QUALITY_ENABLED = orig_enabled


def test_infrared_accepts_many_files():
  """不限上传张数：51 张照单接收（读入目录为临时目录，不落库不推理）。"""
  orig_enabled = settings.INFRARED_QUALITY_ENABLED
  orig_dir = settings.INFRARED_QUALITY_IMAGE_DIR
  orig_create = integration_jobs.create_job
  orig_schedule = integration_jobs.schedule
  captured = {}

  async def fake_create(job_id, files):
    captured['job_id'] = job_id
    captured['count'] = len(files)

  with tempfile.TemporaryDirectory() as tmp:
    settings.INFRARED_QUALITY_ENABLED = True
    settings.INFRARED_QUALITY_IMAGE_DIR = tmp
    integration_jobs.create_job = fake_create
    integration_jobs.schedule = lambda job_id: None
    try:
      files = [
        UploadFile(file=io.BytesIO(b'x'), filename=f'{i}.jpg',
                   headers=Headers({'content-type': 'image/jpeg'}))
        for i in range(51)
      ]
      resp = asyncio.run(infrared.create_infrared_job(files=files))
      assert resp.status_code == 202
      data = _body(resp)['data']
      assert data['status'] == 'queued' and data['file_count'] == 51
      assert captured == {'job_id': data['job_id'], 'count': 51}
    finally:
      settings.INFRARED_QUALITY_ENABLED = orig_enabled
      settings.INFRARED_QUALITY_IMAGE_DIR = orig_dir
      integration_jobs.create_job = orig_create
      integration_jobs.schedule = orig_schedule


def test_report_artifact_rewrite():
  assert reports._artifact_filename(
    '/api/v1/chat/agent/artifacts/t-ds/file.pdf?token=t') == 'file.pdf'
  assert reports._artifact_filename('/x/artifacts/ds/') == ''
  assert reports._artifact_filename('/x/artifacts/onlyname') == ''
  assert reports._artifact_filename('no-marker') == ''

  urls = [
    '/api/v1/chat/agent/artifacts/rz-agent-abc/ds1/event_report_2026-01-05_2026-01-11.pdf',
    'not-an-artifact-url',
  ]
  arts = reports._artifacts('r1', '事件分析报告 · 全国 · 周报', urls)
  assert len(arts) == 1
  art = arts[0]
  assert art['filename'] == 'event_report_2026-01-05_2026-01-11.pdf'
  assert art['download_url'] == (
    '/api/v1/integrations/reports/runs/r1/artifacts/'
    'event_report_2026-01-05_2026-01-11.pdf')
  assert art['download_name'] == '事件分析报告_全国_周报_2026-01-05至2026-01-11.pdf'
  assert 'rz-agent-abc' not in json.dumps(arts, ensure_ascii=False)
  assert '/api/v1/chat/' not in json.dumps(arts, ensure_ascii=False)


def test_report_param_validation():
  cases = [{'offset': -1}, {'limit': 0}, {'limit': 201}, {'days': -1}, {'days': 3651}]
  codes = []
  for kwargs in cases:
    resp = asyncio.run(reports.list_presets(**kwargs))
    assert resp.status_code == 400, kwargs
    codes.append(_body(resp)['error']['code'])
  assert codes == ['invalid_param'] * len(cases)


def main():
  tests = [v for k, v in sorted(globals().items()) if k.startswith('test_')]
  for fn in tests:
    fn()
    print(f'PASS {fn.__name__}')
  print(f'ALL PASS ({len(tests)} items)')


if __name__ == '__main__':
  main()
