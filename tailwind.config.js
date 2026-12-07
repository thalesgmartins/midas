/** @type {import('tailwindcss').Config} */
module.exports = {
  darkMode: 'class',
  content: [
    "./app/web/templates/**/*.html",
    "./app/api/**/*.py",
    "./app/services/charts.py",
    "./app/web/static/js/**/*.js",
  ],
  theme: {
    extend: {
      colors: {
        ink: '#050505',
        surface: '#0e0e10',
        hero: '#161619',
        evergreen: '#161619',
        deep: '#161619',
        marine: '#ffffff',
        sage: '#22c55e',
        offwhite: '#f4f4f5',
        muted: '#8e8e93',
      },
      fontFamily: {
        display: ['Barlow Condensed', 'Arial Narrow', 'sans-serif'],
        sans: ['Instrument Sans', 'Geist', 'system-ui', '-apple-system', 'sans-serif'],
        mono: ['IBM Plex Mono', 'ui-monospace', 'SFMono-Regular', 'monospace'],
      },
    },
  },
  plugins: [],
}
