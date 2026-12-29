import { createRoot } from 'react-dom/client'
import { ThemeProvider } from './components/ThemeContext'
import { AuthProvider } from './components/AuthContext'
import '@mantine/core/styles.css'
import '@mantine/notifications/styles.css'
import './index.css'
import { Root } from './components/Root'
import { initPostHog } from './lib/posthog'

createRoot(document.getElementById('root')!).render(
  <AuthProvider>
    <ThemeProvider>
      <Root />
    </ThemeProvider>
  </AuthProvider>,
)

initPostHog()
