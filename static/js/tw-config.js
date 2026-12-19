/* Design tokens. The neutral, indigo and violet scales are re-pointed at the brand (neutral greys, navy, magenta)
   so every existing utility class in the renderers picks up the new palette without touching the logic. */
tailwind.config = { theme: { extend: {
  fontFamily: {
    sans: ['Poppins', 'ui-sans-serif', 'system-ui', 'sans-serif'],
    mono: ['"JetBrains Mono"', 'ui-monospace', 'SFMono-Regular', 'Consolas', 'monospace'],
  },
  // squared-off boxes to match the cards in app.css (--radius-card)
  borderRadius: { lg: '6px', xl: '6px', '2xl': '8px' },
  colors: {
    brand: { 50: '#fafaf4', 100: '#f5f6e4', 200: '#eef1c6', 300: '#ecf391', 400: '#f3ff47', 500: '#cddd00', 600: '#d1e000', 700: '#abb800', 800: '#858f00', 900: '#5b6105' },
    navy: '#1b2955', magenta: { DEFAULT: '#e81f76', hover: '#d31c6b' }, sun: '#efe743',
    iris: '#e81f76', canvas: '#fafafa',
    slate: { 50: '#fafafa', 100: '#f5f5f5', 200: '#ebebeb', 300: '#d9d9d9', 400: '#9a9a9a', 500: '#737373', 600: '#5c5c5c', 700: '#3d3d3d', 800: '#1f1f1f', 900: '#000000' },
    indigo: { 50: '#eef1f8', 100: '#dfe4f1', 200: '#c3cce5', 300: '#9aa8d1', 400: '#6a7cb5', 500: '#3d5194', 600: '#2a3c75', 700: '#1b2955', 800: '#141f42', 900: '#0d1530' },
    violet: { 50: '#fdf0f6', 100: '#fbdbe9', 200: '#f7b6d2', 300: '#f185b4', 400: '#ec5294', 500: '#e81f76', 600: '#d31c6b', 700: '#b0175a', 800: '#8a1246', 900: '#650d33' },
  },
} } };
