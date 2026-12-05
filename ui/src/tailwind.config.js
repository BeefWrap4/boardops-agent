/** @type {import('tailwindcss').Config} */
module.exports = {
  content: [
    './ui/*.html',
    './ui/static/*.js',
  ],
  theme: {
    extend: {
      fontFamily: {
        sans: ['"Inter"', '"PingFang SC"', '"Microsoft YaHei"', 'system-ui', '-apple-system', 'sans-serif'],
        mono: ['"JetBrains Mono"', '"Consolas"', 'ui-monospace', 'monospace'],
      },
      colors: {
        canvas: '#F8FAFC',
        surface: '#FFFFFF',
        ink: '#0F172A',
        muted: '#64748B',
        line: '#E2E8F0',
        cobalt: '#2563EB',
        tealx: '#0D9488',
        amberx: '#D97706',
      },
    },
  },
  plugins: [],
};
