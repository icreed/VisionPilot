import { Module } from '@nestjs/common';
import { ActionsModule } from '../actions/actions.module';
import { EventsModule } from '../events/events.module';
import { ClipConsumerService } from './clip-consumer.service';
import { EventConsumerService } from './event-consumer.service';
import { TriggerCacheService } from './trigger-cache.service';

/**
 * The worker half of the API process: stream consumers plus the config cache.
 *
 * Co-located with the HTTP app for the MVP, which keeps deployment to one service.
 * They are separable later — nothing here touches the request lifecycle, so moving
 * these into their own process is a change to bootstrap only.
 */
@Module({
  imports: [ActionsModule, EventsModule],
  providers: [EventConsumerService, ClipConsumerService, TriggerCacheService],
  exports: [TriggerCacheService],
})
export class PipelineModule {}
