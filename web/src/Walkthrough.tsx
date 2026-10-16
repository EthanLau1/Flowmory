import { useEffect, useMemo, useRef, type ReactNode } from 'react';
import { demoHtml } from './demo-reference';
import { translate, type Language } from './i18n';

type WalkthroughProps = {
  record?: boolean;
  language?: Language;
  languageSwitch?: ReactNode;
  onClose: () => void;
};

export default function Walkthrough({ record = false, language = 'en', languageSwitch, onClose }: WalkthroughProps) {
  const frame = useRef<HTMLIFrameElement>(null);
  const t = (text: string) => translate(text, language);
  const source = useMemo(() => {
    // The latest reference includes narration. Its own Play/Save video click
    // supplies the user gesture required by browser audio/capture permission.
    const controls = `<style>
      .presentation .operator-panel { display:block!important; }
      .presentation .top-actions { visibility: visible; pointer-events: auto; }
      .presentation .top-actions > button:not(#stop) { visibility: hidden; pointer-events: none; }
    </style>`;
    const startup = `<script>
      document.addEventListener('keydown', event => {
        if (event.key === 'Escape') parent.postMessage({ type: 'flowmory-demo-close' }, '*');
      });
      $('operator-panel')?.classList.remove('hidden');
      $('operator-panel')?.setAttribute('aria-hidden', 'false');
    </script>`;
    return demoHtml.replace('</head>', `${controls}</head>`).replace('</body>', `${startup}</body>`);
  }, []);

  useEffect(() => {
    const receive = (event: MessageEvent) => {
      if (event.source === frame.current?.contentWindow && event.data?.type === 'flowmory-demo-close') onClose();
    };
    const escape = (event: KeyboardEvent) => { if (event.key === 'Escape') onClose(); };
    window.addEventListener('message', receive);
    window.addEventListener('keydown', escape);
    return () => {
      window.removeEventListener('message', receive);
      window.removeEventListener('keydown', escape);
    };
  }, [onClose]);

  return <section aria-label={t('Illustrative Flowmory walkthrough')} style={{ minHeight: '100vh', background: '#fbfcfd' }}>
    <header className="walkthrough-header">
      <span>{t('Illustrative demo · Simulated tool discovery and wallet connection.')}<br />
        {record ? t('Click Save video below to choose a capture source and start recording.') : t('Audio playback needs a click in the demo.')} {t('English narration in this illustrative reference.')}
      </span>
      <div className="top-actions"><button type="button" onClick={onClose}>{t('Return to live workspace')}</button>{languageSwitch}</div>
    </header>
    <iframe ref={frame} title={t('Illustrative Flowmory walkthrough')} srcDoc={source}
      sandbox="allow-scripts allow-downloads allow-same-origin" allow="display-capture; autoplay"
      style={{ width: '100%', height: 'calc(100vh - 68px)', minHeight: 760, border: 0, display: 'block' }} />
  </section>;
}
