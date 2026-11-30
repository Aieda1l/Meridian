import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';

export default defineConfig({
  base: '/admin/',
  resolve: { dedupe: ['react', 'react-dom'] },
  plugins: [react()],
});
