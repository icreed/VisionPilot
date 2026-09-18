import { Module } from '@nestjs/common';
import { APP_GUARD } from '@nestjs/core';
import { ConfigModule } from '@nestjs/config';
import { ScheduleModule } from '@nestjs/schedule';

import { validateEnv } from './config/env';
import { PrismaModule } from './common/prisma/prisma.module';
import { RedisModule } from './common/redis/redis.module';
import { StorageModule } from './common/storage/storage.module';
import { AuditModule } from './common/audit/audit.module';

import { AuthModule } from './modules/auth/auth.module';
import { JwtAuthGuard, RolesGuard } from './modules/auth/guards';
import { SourcesModule } from './modules/sources/sources.module';
import { TriggersModule } from './modules/triggers/triggers.module';
import { CatalogModule } from './modules/catalog/catalog.module';
import { EventsModule } from './modules/events/events.module';
import { ActionsModule } from './modules/actions/actions.module';
import { PipelineModule } from './modules/pipeline/pipeline.module';
import { AdminModule } from './modules/admin/admin.module';
import { HealthModule } from './modules/health/health.module';

@Module({
  imports: [
    ConfigModule.forRoot({
      isGlobal: true,
      // Root .env, since the monorepo keeps one env file for every app.
      envFilePath: ['../../.env', '.env'],
      validate: validateEnv,
    }),
    ScheduleModule.forRoot(),

    PrismaModule,
    RedisModule,
    StorageModule,
    AuditModule,

    AuthModule,
    SourcesModule,
    TriggersModule,
    CatalogModule,
    EventsModule,
    ActionsModule,
    PipelineModule,
    AdminModule,
    HealthModule,
  ],
  providers: [
    // Authentication is default-on. A new controller is protected unless it opts
    // out with @Public() — the safe direction for a product holding camera feeds.
    { provide: APP_GUARD, useClass: JwtAuthGuard },
    { provide: APP_GUARD, useClass: RolesGuard },
  ],
})
export class AppModule {}
