import { Module } from '@nestjs/common';
import { ActionsController } from './actions.controller';
import { ActionOrchestratorService } from './action-orchestrator.service';
import { DeliveryRetryService } from './delivery-retry.service';

@Module({
  controllers: [ActionsController],
  providers: [ActionOrchestratorService, DeliveryRetryService],
  exports: [ActionOrchestratorService],
})
export class ActionsModule {}
