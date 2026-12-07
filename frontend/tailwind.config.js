/** @type {import('tailwindcss').Config} */
export default {
  darkMode: "class",
  content: ["./index.html", "./src/**/*.{ts,tsx}"],
  theme: {
    extend: {
      colors: {
        // Palette triplet vars flip in dark mode via src/index.css,
        // so stock classes like text-slate-500 / bg-white/90 theme automatically.
        white: "rgb(var(--c-white) / <alpha-value>)",
        slate: Object.fromEntries(
          [50, 100, 200, 300, 400, 500, 600, 700, 800, 900, 950].map((s) => [
            s,
            `rgb(var(--c-slate-${s}) / <alpha-value>)`,
          ]),
        ),
        sky: Object.fromEntries(
          [50, 100, 200, 300, 400, 500, 600, 700, 800, 900].map((s) => [
            s,
            `rgb(var(--c-sky-${s}) / <alpha-value>)`,
          ]),
        ),
      },
    },
  },
  plugins: [],
};
