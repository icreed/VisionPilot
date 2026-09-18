import 'reflect-metadata';
import { Logger, ValidationPipe } from '@nestjs/common';
import { NestFactory } from '@nestjs/core';
import { ConfigService } from '@nestjs/config';
import { AppModule } from './app.module';

async function bootstrap(): Promise<void> {
  const app = await NestFactory.create(AppModule, {
    logger: ['error', 'warn', 'log'],
  });

  const config = app.get(ConfigService);
  const logger = new Logger('Bootstrap');

  app.setGlobalPrefix('api');

  app.useGlobalPipes(
    new ValidationPipe({
      // Zod handles body validation; this strips unexpected properties as a
      // second layer of defence on params and queries.
      whitelist: true,
      transform: true,
    }),
  );

  app.enableCors({
    origin: config.get<string>('WEB_BASE_URL') ?? 'http://localhost:3000',
    credentials: true,
  });

  // Lets the stream consumers and cron sweeps finish in flight work instead of
  // being killed mid-delivery on a deploy.
  app.enableShutdownHooks();

  const port = config.get<number>('API_PORT') ?? 4000;
  await app.listen(port, '0.0.0.0');

  logger.log(`VisionPilot API listening on :${port}`);
  logger.log(
    `Notifications dry-run: ${config.get<boolean>('NOTIFICATIONS_DRY_RUN')}`,
  );
}

void bootstrap();
