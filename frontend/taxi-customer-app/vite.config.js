import { defineConfig } from 'vite'
import vue from '@vitejs/plugin-vue'
import { VitePWA } from 'vite-plugin-pwa'
import { fileURLToPath, URL } from 'node:url'

export default defineConfig({
  plugins: [
    vue(),
    VitePWA({
      registerType: 'autoUpdate',
      includeAssets: ['favicon.svg', 'logo-pin.svg', 'icons/*.png'],
      manifest: {
        name: 'TaxiCerca',
        short_name: 'TaxiCerca',
        description: 'La app de taxis que funciona en tu WhatsApp',
        theme_color: '#FACC15',
        background_color: '#ffffff',
        display: 'standalone',
        orientation: 'portrait',
        scope: '/',
        start_url: '/',
        icons: [
          {
            src: '/icons/icon-192x192.png',
            sizes: '192x192',
            type: 'image/png'
          },
          {
            src: '/icons/icon-512x512.png',
            sizes: '512x512',
            type: 'image/png',
            purpose: 'any maskable'
          }
        ]
      },
      workbox: {
        // /cliente no es una ruta de Vue Router: es un alias que nginx
        // redirige a "/" (link legacy compartido por WhatsApp). Sin este
        // denylist, el SW intercepta la navegación con el index.html
        // cacheado antes de que nginx pueda redirigir — Vue Router no
        // encuentra ruta para /cliente y <router-view> queda vacío.
        navigateFallbackDenylist: [/^\/driver/, /^\/admin/, /^\/cliente$/, /^\/guia-base/, /^\/pedir$/],
        globPatterns: ['**/*.{js,css,html,ico,png,svg,woff2}'],
        runtimeCaching: [
          {
            urlPattern: /^https:\/\/.*\.(json)$/,
            handler: 'NetworkFirst',
            options: {
              cacheName: 'api-cache',
              expiration: {
                maxEntries: 50,
                maxAgeSeconds: 5 * 60
              }
            }
          }
        ]
      }
    })
  ],
  resolve: {
    alias: {
      '@': fileURLToPath(new URL('./src', import.meta.url))
    }
  },
  server: {
    port: 3004,
    host: true
  }
})
