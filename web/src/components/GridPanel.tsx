import React, { useEffect, useLayoutEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { GripVertical, Maximize2, Minimize2 } from 'lucide-react';

interface GridPanelProps {
  id: string;
  title: string;
  meta?: React.ReactNode;
  headerActions?: React.ReactNode;
  isLocked?: boolean;
  isMaximized?: boolean;
  onToggleMaximize?: (id: string) => void;
  noPad?: boolean;
  children: React.ReactNode;
}

export const GridPanel: React.FC<GridPanelProps> = ({
  id,
  title,
  meta,
  headerActions,
  isLocked = false,
  isMaximized = false,
  onToggleMaximize,
  noPad = true,
  children,
}) => {
  const inlineSlotRef = useRef<HTMLDivElement | null>(null);
  const backdropRef = useRef<HTMLDivElement | null>(null);
  // Stable portal container keeps children mounted across maximize/restore (never unmounts drafts/refs).
  const [portalHost] = useState<HTMLDivElement>(() => {
    const el = document.createElement('div');
    el.className = 'grid-panel-portal-host';
    return el;
  });

  useLayoutEffect(() => {
    const target = isMaximized ? backdropRef.current : inlineSlotRef.current;
    if (target && portalHost.parentElement !== target) {
      target.appendChild(portalHost);
    }
    return () => {
      if (portalHost.parentElement === target) {
        portalHost.remove();
      }
    };
  }, [isMaximized, portalHost]);

  useEffect(() => {
    if (!isMaximized || !onToggleMaximize) return;
    const onKey = (e: KeyboardEvent) => {
      // The command palette consumes Escape first (capture phase) when it is open.
      if (e.key === 'Escape' && !e.defaultPrevented) {
        onToggleMaximize(id);
      }
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [id, isMaximized, onToggleMaximize]);

  const panelContent = (
    <div
      className={isMaximized ? 'panel panel-maximized-frame' : 'panel'}
      role={isMaximized ? 'dialog' : undefined}
      aria-modal={isMaximized ? true : undefined}
      aria-label={isMaximized ? title : undefined}
    >
      <div className="panel-header">
        <div className="panel-header-left">
          {!isLocked && !isMaximized && (
            <span className="panel-drag-handle" title="Drag to reposition panel">
              <GripVertical size={12} />
            </span>
          )}
          <span className="panel-title">{title}</span>
          {meta && <span className="panel-meta">{meta}</span>}
        </div>
        <div className="panel-header-right">
          {headerActions}
          {onToggleMaximize && (
            <button
              type="button"
              className="panel-icon-btn"
              onClick={() => onToggleMaximize(id)}
              title={isMaximized ? 'Restore panel (Esc)' : 'Maximize panel'}
              aria-label={isMaximized ? `Restore ${title}` : `Maximize ${title}`}
            >
              {isMaximized ? <Minimize2 size={12} /> : <Maximize2 size={12} />}
            </button>
          )}
        </div>
      </div>
      <div className={noPad ? 'panel-body' : 'panel-body panel-body-pad'}>{children}</div>
    </div>
  );

  return (
    <>
      <div
        ref={inlineSlotRef}
        className={isMaximized ? 'grid-panel-slot is-maximized' : 'grid-panel-slot'}
      />
      {isMaximized &&
        createPortal(
          <div
            ref={backdropRef}
            className="panel-maximized-backdrop"
            onMouseDown={(e) => {
              if (e.target === e.currentTarget && onToggleMaximize) {
                onToggleMaximize(id);
              }
            }}
          />,
          document.body
        )}
      {createPortal(panelContent, portalHost)}
    </>
  );
};
