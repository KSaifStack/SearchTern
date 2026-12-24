import { createContext, useContext } from "react"

export type Theme = "light" | "dark"

export interface ThemeContextType {
    theme: Theme
    toggleTheme: () => void
    setTheme: (t: Theme) => void
}

/** See useTracker.ts: a module exporting a component and a hook breaks Fast Refresh. */
export const ThemeContext = createContext<ThemeContextType | undefined>(undefined)

export const useTheme = () => {
    const ctx = useContext(ThemeContext)
    if (!ctx) throw new Error("useTheme must be used within a ThemeProvider")
    return ctx
}
