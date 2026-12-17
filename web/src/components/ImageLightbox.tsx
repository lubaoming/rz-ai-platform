import { useEffect, useState } from 'react';
import { X } from 'lucide-react';
import { cn } from '@/lib/utils';

interface ImageLightboxProps {
  src: string;
  alt?: string;
  onClose: () => void;
}

/** 图片全屏放大：点图片切 1x/2x（2x 可滚动），点遮罩或 Esc 关闭。 */
export function ImageLightbox({ src, alt, onClose }: ImageLightboxProps) {
  const [zoomed, setZoomed] = useState(false);

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') onClose();
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [onClose]);

  return (
    <div
      role="dialog"
      aria-modal="true"
      className="fixed inset-0 z-[60] flex items-center justify-center bg-black/85"
      onClick={onClose}
    >
      <button
        onClick={(e) => {
          e.stopPropagation();
          onClose();
        }}
        className="absolute right-4 top-4 z-10 rounded-full bg-white/10 p-2 text-white transition-colors hover:bg-white/20"
        aria-label="关闭"
        data-tip="关闭"
      >
        <X className="size-5" />
      </button>
      <div
        className={cn(
          'h-full w-full',
          zoomed ? 'overflow-auto' : 'flex items-center justify-center overflow-hidden',
        )}
        onClick={onClose}
      >
        <img
          src={src}
          alt={alt || ''}
          onClick={(e) => {
            e.stopPropagation();
            setZoomed((z) => !z);
          }}
          className={cn(
            zoomed
              ? 'block h-auto max-w-none cursor-zoom-out'
              : 'max-h-full max-w-full cursor-zoom-in object-contain',
          )}
          style={zoomed ? { width: '200%', margin: '0 auto' } : undefined}
        />
      </div>
    </div>
  );
}

export default ImageLightbox;
