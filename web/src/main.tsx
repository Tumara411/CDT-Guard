import { StrictMode } from 'react'
import { createRoot } from 'react-dom/client'
import App from './App'
import { applySkin } from './theme'

const bootSkin = (window as unknown as { __BOOT_SKIN__?: string }).__BOOT_SKIN__
applySkin(bootSkin)

const container = document.getElementById('root')
if (!container) throw new Error('#root 不存在')

createRoot(container).render(
  <StrictMode>
    <App />
  </StrictMode>,
)
