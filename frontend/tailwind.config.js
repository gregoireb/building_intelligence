/** @type {import('tailwindcss').Config} */
export default {
  content: ['./index.html', './src/**/*.{ts,tsx}'],
  theme: {
    extend: {
      colors: {
        ink: '#0f172a',
        mist: '#e2e8f0',
        accent: '#005ea8',
        accentDark: '#004d89',
        accentSoft: '#eaf2fb',
      },
    },
  },
  plugins: [],
}
