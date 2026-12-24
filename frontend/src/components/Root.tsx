import { MantineProvider } from '@mantine/core'
import { Notifications } from '@mantine/notifications'
import { useTheme } from './useTheme'
import App from '../App'

const mantineTheme = {
  fontFamily: "'Lexend', sans-serif",
  colors: {
    brand: [
      '#ebf7f0',
      '#d8ecdf',
      '#b1d8be',
      '#87c49b',
      '#62b37d',
      '#49a667',
      '#379e59',
      '#2d7a4f',
      '#227b40',
      '#166a34',
    ] as const
  },
  primaryColor: 'brand' as const,
  primaryShade: 7 as const
}

export function Root() {
  const { theme } = useTheme()
  return (
    <MantineProvider forceColorScheme={theme} theme={mantineTheme}>
      <Notifications position="bottom-right" />
      <App />
    </MantineProvider>
  )
}
