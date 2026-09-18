import { Module } from '@nestjs/common';
import { AdminController } from './admin.controller';
import { ModelBindingsService } from './model-bindings.service';

@Module({
  controllers: [AdminController],
  providers: [ModelBindingsService],
  exports: [ModelBindingsService],
})
export class AdminModule {}
