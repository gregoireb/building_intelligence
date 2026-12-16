import { defineConfig } from 'vite'
import react from '@vitejs/plugin-react'

// https://vitejs.dev/config/
export default defineConfig({
  plugins: [react()],
  // Read VITE_* variables from the repository-root .env shared with the backend.
  // Only VITE_-prefixed keys are exposed to the bundle.
  envDir: '..',
})
