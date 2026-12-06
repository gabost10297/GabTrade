/// <reference types="vite/client" />

declare global {
  interface Window {
    tradingDesk: {
      getBackendConfig: () => Promise<{ url: string; token: string }>;
    };
  }
}

export {};