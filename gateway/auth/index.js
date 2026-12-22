import { createDevAuth } from './dev.js';
import { createExternalAuth } from './session.js';

export function createAuth(config, deps = {}) {
  switch (config.authMode) {
    case 'external':
      return createExternalAuth(config, deps);
    case 'dev':
      return createDevAuth(config);
    default:
      throw new Error(`Неизвестный AUTH_MODE: ${config.authMode}`);
  }
}
