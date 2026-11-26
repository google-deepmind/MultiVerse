# Desktop frontend

See [../README.md](../README.md) for supported build and launch commands.

The desktop shell lives in `src/`. Service apps live in `../apps/*/frontend/`
and are discovered through their `manifest.json` and `App.tsx` files.
Use relative API and icon URLs so the desktop works inside the visualizer's
`/pg/<instance>/` proxy. Built assets are generated, not committed.

With Node 24, run from `visualizer/desktop-gui/frontend/`:

```sh
npm ci
npm test
npm run build
```

The production bundle is selected through the visualizer; a standalone Vite
server does not supply playground authentication. If using Vite for local
frontend development, keep it on loopback and configure a suitable local proxy.
