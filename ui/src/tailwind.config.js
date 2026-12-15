/** @type {import('tailwindcss').Config} */
module.exports = {
  content: [
    './ui/*.html',
    './ui/static/*.js',
    './ui/static/app/*.js',
  ],
  theme: {
    extend: {
      fontFamily: {
        sans: ['"Inter"', '"PingFang SC"', '"Microsoft YaHei"', 'system-ui', '-apple-system', 'sans-serif'],
        mono: ['"SF Mono"', '"JetBrains Mono"', '"Consolas"', '"PingFang SC"', '"Microsoft YaHei"'],
      },
      colors: {
        sidebar: '#F7F8FA',
        canvas: '#FFFFFF',
        surface: '#FFFFFF',
        ink: '#0F172A',
        muted: '#64748B',
        line: '#E5E7EB',
        cobalt: '#2563EB',
        tealx: '#0D9488',
        amberx: '#D97706',
      },
      boxShadow: {
        xs: '0 1px 2px rgba(15, 23, 42, 0.04)',
      },
    },
  },
  plugins: [],
};
