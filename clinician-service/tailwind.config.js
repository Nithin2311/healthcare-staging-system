/** @type {import('tailwindcss').Config} */
module.exports = {
  content: [
    "./templates/**/*.html",
    "./static/**/*.js",
    "./clinicians/**/*.py",
    "./node_modules/flowbite/**/*.js",
  ],
  theme: {
    extend: {
      fontFamily: {
        sora: ["Sora", "system-ui", "sans-serif"],
        dm:   ["DM Sans", "system-ui", "sans-serif"],
      },
      colors: {
        clinical: {
          50:  "#eff6ff",
          100: "#dbeafe",
          500: "#2563eb",
          600: "#1d4ed8",
          700: "#1e40af",
          900: "#1e3a8a",
        },
      },
      boxShadow: {
        card:    "0 1px 3px 0 rgb(0 0 0 / 0.07), 0 1px 2px -1px rgb(0 0 0 / 0.07)",
        "card-md": "0 4px 6px -1px rgb(0 0 0 / 0.07), 0 2px 4px -2px rgb(0 0 0 / 0.07)",
      },
    },
  },
  plugins: [
    require("daisyui"),
    require("flowbite/plugin"),
    require("@tailwindcss/forms")({ strategy: "class" }),
    require("@tailwindcss/typography"),
  ],
  daisyui: {
    themes: [
      "light",
      "corporate",
      "cupcake",
      {
        healthcare: {
          "primary":           "#2563eb",
          "primary-content":   "#ffffff",
          "secondary":         "#0891b2",
          "secondary-content": "#ffffff",
          "accent":            "#10b981",
          "accent-content":    "#ffffff",
          "neutral":           "#374151",
          "neutral-content":   "#ffffff",
          "base-100":          "#ffffff",
          "base-200":          "#f9fafb",
          "base-300":          "#f3f4f6",
          "base-content":      "#111827",
          "info":              "#0ea5e9",
          "info-content":      "#ffffff",
          "success":           "#10b981",
          "success-content":   "#ffffff",
          "warning":           "#f59e0b",
          "warning-content":   "#000000",
          "error":             "#ef4444",
          "error-content":     "#ffffff",
          "--rounded-box":     "0.75rem",
          "--rounded-btn":     "0.5rem",
          "--rounded-badge":   "9999px",
          "--tab-radius":      "0.5rem",
        },
      },
    ],
    darkTheme: false,
    base: true,
    styled: true,
    utils: true,
    logs: false,
  },
};
