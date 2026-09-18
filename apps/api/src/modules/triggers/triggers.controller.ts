import {
  Body,
  Controller,
  Delete,
  Get,
  Param,
  Patch,
  Post,
  Query,
} from '@nestjs/common';
import { zodBody } from '../../common/zod-validation.pipe';
import { CurrentUser, Roles } from '../auth/decorators';
import type { AuthUser } from '../auth/auth.types';
import { TriggersService } from './triggers.service';
import {
  createActionSchema,
  createTriggerSchema,
  updateActionSchema,
  updateTriggerSchema,
  type CreateActionDto,
  type CreateTriggerDto,
  type UpdateActionDto,
  type UpdateTriggerDto,
} from './triggers.dto';

@Controller('triggers')
export class TriggersController {
  constructor(private readonly triggers: TriggersService) {}

  @Get()
  list(@CurrentUser() user: AuthUser, @Query('sourceId') sourceId?: string) {
    return this.triggers.list(user, sourceId);
  }

  @Get(':id')
  get(@CurrentUser() user: AuthUser, @Param('id') id: string) {
    return this.triggers.get(user, id);
  }

  @Roles('ADMIN')
  @Post()
  create(
    @CurrentUser() user: AuthUser,
    @Body(zodBody(createTriggerSchema)) dto: CreateTriggerDto,
  ) {
    return this.triggers.create(user, dto);
  }

  @Roles('ADMIN')
  @Patch(':id')
  update(
    @CurrentUser() user: AuthUser,
    @Param('id') id: string,
    @Body(zodBody(updateTriggerSchema)) dto: UpdateTriggerDto,
  ) {
    return this.triggers.update(user, id, dto);
  }

  @Roles('ADMIN')
  @Delete(':id')
  remove(@CurrentUser() user: AuthUser, @Param('id') id: string) {
    return this.triggers.remove(user, id);
  }

  // ---------------- actions ----------------

  @Roles('ADMIN')
  @Post(':id/actions')
  addAction(
    @CurrentUser() user: AuthUser,
    @Param('id') triggerId: string,
    @Body(zodBody(createActionSchema)) dto: CreateActionDto,
  ) {
    return this.triggers.addAction(user, triggerId, dto);
  }

  @Roles('ADMIN')
  @Patch(':id/actions/:actionId')
  updateAction(
    @CurrentUser() user: AuthUser,
    @Param('id') triggerId: string,
    @Param('actionId') actionId: string,
    @Body(zodBody(updateActionSchema)) dto: UpdateActionDto,
  ) {
    return this.triggers.updateAction(user, triggerId, actionId, dto);
  }

  @Roles('ADMIN')
  @Delete(':id/actions/:actionId')
  removeAction(
    @CurrentUser() user: AuthUser,
    @Param('id') triggerId: string,
    @Param('actionId') actionId: string,
  ) {
    return this.triggers.removeAction(user, triggerId, actionId);
  }
}
