/// <reference types="vite/client" />

import type { SignalNotificationPayload } from "./types/market";

declare global {
  interface Window {
    tradingDesk: {
      getBackendConfig: () => Promise<{ url: string; token: string }>;
    };
    gabtrade?: {
      notifySignal: (payload: SignalNotificationPayload) => Promise<boolean>;
    };
  }
}

export {};
