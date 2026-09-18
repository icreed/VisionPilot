import { Module } from '@nestjs/common';
import { ConfigModule, ConfigService } from '@nestjs/config';
import { JwtModule } from '@nestjs/jwt';
import { EventsController } from './events.controller';
import { EventsService } from './events.service';
import { EventsGateway } from './events.gateway';
import { RetentionService } from './retention.service';

@Module({
  imports: [
    // The gateway verifies handshake tokens itself, so it needs JwtService.
    JwtModule.registerAsync({
      imports: [ConfigModule],
      inject: [ConfigService],
      useFactory: (config: ConfigService) => ({
        secret: config.getOrThrow<string>('JWT_SECRET'),
      }),
    }),
  ],
  controllers: [EventsController],
  providers: [EventsService, EventsGateway, RetentionService],
  exports: [EventsService, EventsGateway],
})
export class EventsModule {}
