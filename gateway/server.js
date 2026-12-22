import fs from 'node:fs';
import { fileURLToPath } from 'node:url';
import { createApp } from './core/app.js';
import { ConfigError, loadConfig } from './core/config.js';
import { createLogger } from './core/log.js';

export async function main(env = process.env) {
  let config;
  try {
    config = loadConfig(env);
  } catch (err) {
    if (!(err instanceof ConfigError)) throw err;
    process.stderr.write(`Шлюз не запущен: ошибка конфигурации\n${err.problems.map((p) => `  - ${p}`).join('\n')}\n`);
    process.exitCode = 2;
    return null;
  }

  const logger = createLogger({ level: config.logLevel });
  const app = createApp(config, { logger });
  const address = await app.listen();
  logger.info('listening', {
    host: address.address,
    port: address.port,
    env: config.env,
    auth: config.authMode,
    origin: config.publicOrigin,
  });

  let stopping = false;
  const shutdown = async (signal) => {
    if (stopping) {
      logger.warn('forced exit', { signal });
      process.exit(1);
    }
    stopping = true;
    logger.info('shutting down', { signal });
    await app.close({ graceMs: 5000 });
    logger.info('stopped');
    process.exit(0);
  };
  process.on('SIGTERM', () => shutdown('SIGTERM'));
  process.on('SIGINT', () => shutdown('SIGINT'));
  process.on('uncaughtException', (err) => {
    logger.error('uncaught exception', { name: err?.name, message: err?.message, stack: err?.stack });
    process.exit(1);
  });
  return app;
}

const invokedDirectly =
  process.argv[1] && fs.realpathSync(process.argv[1]) === fs.realpathSync(fileURLToPath(import.meta.url));
if (invokedDirectly) await main();
