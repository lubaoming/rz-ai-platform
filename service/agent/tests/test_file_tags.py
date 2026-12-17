"""`<file>` 标签服务端规范化自检（纯 assert，不连网不连库）：

`python -m service.agent.tests.test_file_tags`
"""

import json
import tempfile
from pathlib import Path

from config.settings import settings
from service.agent import file_tags

TI = 'rz-agent-sess1'
ART = '/api/v1/chat/agent/artifacts/rz-agent-sess1'


def _setup(td: str):
  settings.AGENT_ANALYSIS_DATA_DIR = td
  th = Path(td) / TI
  (th / 'ds1').mkdir(parents=True)
  (th / 'ds1' / 'report.pdf').write_bytes(b'%PDF')
  (th / 'ds1' / 'view.csv').write_text('a,b\n1,2\n')
  (th / 'security').mkdir()
  (th / 'security' / 'clip--A1-20261216-100623-1.mp4').write_bytes(b'v')
  (th / 'workspace').mkdir()
  (th / 'workspace' / 'report.md').write_text('# hi')
  return th


def test_registry_sources() -> None:
  reg = file_tags.ArtifactRegistry()
  reg.add_tool_result('analysis_exec', json.dumps({
    'artifacts': [{'name': '报告.pdf', 'url': f'{ART}/ds1/report.pdf', 'size': 3}],
    'records_url': f'{ART}/ds1/records',
  }, ensure_ascii=False))
  reg.add_tool_result('video_create', json.dumps({
    'video_url': '/api/v1/chat/agent-video/task_x/video?t=abc',
  }, ensure_ascii=False))
  reg.add_tool_result('incident_report', json.dumps({
    'attachments': [{'file_tag': f'<file url="{ART}/ds1/view.csv" name="事件明细"/>'}],
  }, ensure_ascii=False))
  names = {e['name'] for e in reg.all_entries()}
  assert '报告.pdf' in names, names
  assert '交互表格' in names, names
  assert '视频' in names, names
  assert '事件明细' in names, names
  # 泛化 url 字段不采（只有 analysis_write_file 例外）
  reg.add_tool_result('other_tool', json.dumps({'url': '/api/v1/chat/agent/artifacts/x'}, ensure_ascii=False))
  assert reg.find_by_url('/api/v1/chat/agent/artifacts/x') is None
  reg.add_tool_result('analysis_write_file', json.dumps({
    'url': f'{ART}/workspace/report.md', 'name': '报告.md',
  }, ensure_ascii=False))
  assert reg.find_by_url(f'{ART}/workspace/report.md') is not None
  # 非合法 JSON 走正则兜底
  bad = file_tags.ArtifactRegistry()
  bad.add_tool_result('x', 'oops "records_url":"/api/v1/chat/agent/artifacts/rz-agent-sess1/ds1/records"')
  assert bad.find_by_url(f'{ART}/ds1/records') is not None
  bad.add_tool_result('incident_report', f'<file url="{ART}/workspace/report.md" name="报告"/>')
  assert bad.find_by_url(f'{ART}/workspace/report.md') is not None
  print('ok test_registry_sources')


def test_validate() -> None:
  with tempfile.TemporaryDirectory() as td:
    _setup(td)
    v = file_tags.validate_artifact_url
    assert v(TI, f'{ART}/ds1/report.pdf') == f'{ART}/ds1/report.pdf'
    assert v(TI, f'{ART}/ds1/records') == f'{ART}/ds1/records'
    assert v(TI, f'{ART}/ds1/records?file=view.csv') == f'{ART}/ds1/records?file=view.csv'
    assert v(TI, f'{ART}/ds1/records?file=missing.csv') is None
    assert v(TI, f'{ART}/ds1/records?file=../report.pdf') is None
    assert v(TI, f'{ART}/ds1/missing.pdf') is None
    # thread_id 不一致 / 路径穿越 / 非法 dataset
    assert v(TI, '/api/v1/chat/agent/artifacts/other/ds1/report.pdf') is None
    assert v(TI, f'{ART}/../ds1/report.pdf') is None
    assert v(TI, f'{ART}/ds1/../workspace/report.md') is None
    assert v(TI, f'{ART}/ds1/..%2Fworkspace') is None
    # 视频形状（带签名）
    assert v(TI, '/api/v1/chat/agent-video/task_x/video?t=abc') is not None
    assert v(TI, '/api/v1/chat/agent-video/bad id/video') is None
    print('ok test_validate')


def test_canonicalize_tag() -> None:
  with tempfile.TemporaryDirectory() as td:
    _setup(td)
    reg = file_tags.ArtifactRegistry()
    reg.add_tool_result('security', json.dumps({'artifacts': [{
      'name': 'clip--A1-20261216-100623-1.mp4',
      'url': f'{ART}/security/clip--A1-20261216-100623-1.mp4',
    }]}, ensure_ascii=False))
    reg.add_tool_result('analysis_exec', json.dumps({
      'artifacts': [{'name': '报告.pdf', 'url': f'{ART}/ds1/report.pdf'}],
    }, ensure_ascii=False))
    c = file_tags.canonicalize_tag
    # 正确 url：原样保留模型的可读 name
    out = c(f' url="{ART}/ds1/report.pdf" name="我的报告"', reg, TI)
    assert out == f'<file url="{ART}/ds1/report.pdf" name="我的报告"/>', out
    # 抄错 url：按相似度唯一修复，保留模型 name
    typo = '/api/v1/chat/agent/artifacts/rz-agent-sess1/security/clip--A1-202616-100623-1.mp4'
    out = c(f' url="{typo}" name="A1视频"', reg, TI)
    assert out == (
      f'<file url="{ART}/security/clip--A1-20261216-100623-1.mp4" name="A1视频"/>'
    ), out
    # 完全编造的 url：降级为纯文本（不出坏卡片）
    out = c(' url="/api/v1/chat/agent/artifacts/rz-agent-sess1/ds1/fake.pdf" name="假文件"', reg, TI)
    assert out == '假文件', out
    # 只有 name：registry 精确命中
    out = c(' name="报告.pdf"', reg, TI)
    assert out == f'<file url="{ART}/ds1/report.pdf" name="报告.pdf"/>', out
    # 只有 name：registry 没有 → 会话目录按文件名反查（workspace/report.md）
    out = c(' name="report.md"', reg, TI)
    assert out == f'<file url="{ART}/workspace/report.md" name="report.md"/>', out
    # 全解析不到：降级纯文本
    out = c(' url="https://example.com/x" name="外部链接"', None, TI)
    assert out == '外部链接', out
    # 转义成 \" 的 tool-result 预览标签：原样返回
    raw = ' url=\\"x\\" name=\\"y\\"'
    assert c(raw, reg, TI) == f'<file{raw}/>'
    # name 里的双引号换成单引号（防打断前端属性解析）
    reg.add_tool_result('analysis_exec', json.dumps({
      'artifacts': [{'name': '报"告', 'url': f'{ART}/ds1/view.csv'}],
    }, ensure_ascii=False))
    out2 = c(f' url="{ART}/ds1/view.csv"', reg, TI)
    assert out2 == f'<file url="{ART}/ds1/view.csv" name="报\'告"/>', out2
    print('ok test_canonicalize_tag')


def test_stream_filter() -> None:
  with tempfile.TemporaryDirectory() as td:
    _setup(td)
    reg = file_tags.ArtifactRegistry()
    reg.add_tool_result('analysis_exec', json.dumps({
      'artifacts': [{'name': '报告.pdf', 'url': f'{ART}/ds1/report.pdf'}],
    }, ensure_ascii=False))
    f = file_tags.FileTagStreamFilter(reg, TI)
    # 普通文本逐字不变，跨 chunk 的 `<file` 前缀被截留后正确拼回
    assert f.feed('前面文字<') == '前面文字'
    assert f.feed('文<fi') == '<文'
    assert f.feed('le url="bad" name="报告.pdf"/>尾部') == (
      f'<file url="{ART}/ds1/report.pdf" name="报告.pdf"/>尾部'
    ), 'chunk split fail'
    assert f.flush() == ''
    # 未闭合超 600 字符：判定非标签，原样放出
    g = file_tags.FileTagStreamFilter(None, TI)
    long_text = '<file ' + 'x' * 700
    out = g.feed(long_text) + g.flush()
    assert out == long_text, (len(out), len(long_text))
    # flush 吐出尾部残留
    h = file_tags.FileTagStreamFilter(None, TI)
    assert h.feed('abc<fi') == 'abc'
    assert h.flush() == '<fi'
    # 畸形 `<file ...>`（无 />）：原样放出并继续
    k = file_tags.FileTagStreamFilter(None, TI)
    assert k.feed('<file x="1">后文') == '<file x="1">后文'
    print('ok test_stream_filter')


def test_canonicalize_text() -> None:
  with tempfile.TemporaryDirectory() as td:
    _setup(td)
    text = f'a <file url="{ART}/ds1/report.pdf" name="报告.pdf"/> b <file name="report.md"/> c'
    once = file_tags.canonicalize_text(text, None, TI)
    assert f'<file url="{ART}/ds1/report.pdf" name="报告.pdf"/>' in once
    assert f'<file url="{ART}/workspace/report.md" name="report.md"/>' in once, once
    assert file_tags.canonicalize_text(once, None, TI) == once
    print('ok test_canonicalize_text')


def test_append_unreferenced() -> None:
  with tempfile.TemporaryDirectory() as td:
    _setup(td)
    reg = file_tags.ArtifactRegistry()
    reg.add_tool_result('analysis_exec', json.dumps({
      'artifacts': [{'name': '报告.pdf', 'url': f'{ART}/ds1/report.pdf'}],
      'records_url': f'{ART}/ds1/records',
    }, ensure_ascii=False))
    reg.add_tool_result('video_create', json.dumps({
      'video_url': '/api/v1/chat/agent-video/task_x/video?t=old',
    }, ensure_ascii=False))
    # 正文已引用 report.pdf 与 records（`?t=` 换签名也算已引用）→ 只补视频一张
    text = (
      f'看这里 <file url="{ART}/ds1/report.pdf" name="报告.pdf"/> '
      f'<file url="{ART}/ds1/records" name="表格"/> '
      '<file url="/api/v1/chat/agent-video/task_x/video?t=new" name="视频"/>'
    )
    appended, new_text = file_tags.append_unreferenced(text, reg, TI)
    assert appended == '', appended
    assert new_text == text
    # 正文漏引用 → 追加权威标签；工具结果预览里的 file_tag 不算已引用
    preview = (
      f'正文\n<tool-result name="analysis_exec">'
      f'{{"artifacts":[{{"url":"{ART}/ds1/report.pdf"}}]}}</tool-result>'
    )
    appended, new_text = file_tags.append_unreferenced(preview, reg, TI)
    assert f'<file url="{ART}/ds1/report.pdf" name="报告.pdf"/>' in appended, appended
    assert f'<file url="{ART}/ds1/records" name="交互表格"/>' in appended, appended
    assert '<file url="/api/v1/chat/agent-video/task_x/video?t=old" name="视频"/>' in appended
    assert new_text == preview + appended
    assert appended.count('<file ') == 3, appended
    # 失效链接不补
    bad = file_tags.ArtifactRegistry()
    bad.add_tool_result('analysis_exec', json.dumps({
      'artifacts': [{'name': 'x.pdf', 'url': f'{ART}/ds1/not_there.pdf'}],
    }, ensure_ascii=False))
    assert file_tags.append_unreferenced('正文', bad, TI) == ('', '正文')
    # registry 为空
    assert file_tags.append_unreferenced('正文', None, TI) == ('', '正文')
    print('ok test_append_unreferenced')


if __name__ == '__main__':
  test_registry_sources()
  test_validate()
  test_canonicalize_tag()
  test_stream_filter()
  test_canonicalize_text()
  test_append_unreferenced()
  print('ALL PASS')
