import { defineConfig } from 'vitest/config'
import react from '@vitejs/plugin-react'

// https://vitejs.dev/config/
export default defineConfig({
  plugins: [react()],
  // Read VITE_* variables from the repository-root .env shared with the backend.
  // Only VITE_-prefixed keys are exposed to the bundle.
  envDir: '..',
  test: {
    environment: 'jsdom',
    globals: false,
    setupFiles: ['./src/test/setup.ts'],
    include: ['src/**/*.test.{ts,tsx}'],
    // Tests run without OIDC (development mode), whatever the local .env says.
    env: { VITE_AUTH_ENABLED: 'false', VITE_API_URL: 'http://api.test' },
  },
})
