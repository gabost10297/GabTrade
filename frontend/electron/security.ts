import { app, session } from "electron";
import crypto from "node:crypto";

export function resolveApiToken(): string {
  if (app.isPackaged) {
    return crypto.randomBytes(32).toString("hex");
  }
  const devToken = process.env.GABTRADE_API_TOKEN;
  if (!devToken) {
    throw new Error(
      "Brak GABTRADE_API_TOKEN w środowisku dev. Wygeneruj token i załaduj .env."
    );
  }
  return devToken;
}

export function isTrustedRendererUrl(
  url: string,
  isDev: boolean,
  devServerUrl: string,
  rendererFileUrl: string
): boolean {
  if (isDev) {
    return url.startsWith(devServerUrl);
  }
  return (
    url === rendererFileUrl ||
    url.startsWith(`${rendererFileUrl}#`) ||
    url.startsWith(`${rendererFileUrl}?`)
  );
}

export function setupSessionSecurity(
  activeBackendUrl: string,
  isDev: boolean,
  devServerUrl: string
): void {
  const wsBackendOrigin = activeBackendUrl.replace(/^http/, "ws");
  const wsDevOrigin = devServerUrl.replace(/^http/, "ws");

  const csp = isDev
    ? `default-src 'self' ${devServerUrl}; script-src 'self' 'unsafe-inline' ${devServerUrl}; style-src 'self' 'unsafe-inline'; connect-src 'self' ${devServerUrl} ${wsDevOrigin} ${activeBackendUrl} ${wsBackendOrigin}; img-src 'self' data:; object-src 'none'; base-uri 'none';`
    : `default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; connect-src 'self' ${activeBackendUrl} ${wsBackendOrigin}; img-src 'self' data:; font-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none';`;

  session.defaultSession.webRequest.onHeadersReceived((details, callback) => {
    callback({
      responseHeaders: {
        ...details.responseHeaders,
        "Content-Security-Policy": [csp],
      },
    });
  });

  // Odrzucaj wszystkie prośby o uprawnienia (kamera, mikrofon, lokalizacja, powiadomienia)
  session.defaultSession.setPermissionRequestHandler((_wc, _perm, cb) => cb(false));
  session.defaultSession.setPermissionCheckHandler(() => false);
}
