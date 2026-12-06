/// <reference types="vite/client" />

declare global {
  interface Window {
    gabTrade: {
      getBackendUrl: () => Promise<string>;
    };
  }
}

export {};