import { StrictMode } from 'react';
import { createRoot } from 'react-dom/client';
import './styles.css';
import './nav.css';
import './voice.css';
// 各页复用同一套标题、页签和表单，首次直达时也需要它们。
import './settings.css';
import './components/editor-controls.css';
import App from './App';
import './form-controls.css';
import { initTheme } from './theme';

initTheme();

const container = document.getElementById('root');
if (!container) {
  throw new Error('缺少 #root 挂载点');
}

createRoot(container).render(
  <StrictMode>
    <App />
  </StrictMode>,
);
