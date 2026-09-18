import {
  Body,
  Controller,
  Delete,
  Get,
  Param,
  Patch,
  Post,
} from '@nestjs/common';
import { zodBody } from '../../common/zod-validation.pipe';
import { CurrentUser, PlatformAdminOnly } from '../auth/decorators';
import type { AuthUser } from '../auth/auth.types';
import { ModelBindingsService } from './model-bindings.service';
import {
  createBindingSchema,
  updateBindingSchema,
  type CreateBindingDto,
  type UpdateBindingDto,
} from './model-bindings.dto';

/**
 * Platform administration. Guarded at the class level, so every route added here
 * inherits the restriction rather than relying on each one being annotated.
 */
@PlatformAdminOnly()
@Controller('admin/model-bindings')
export class AdminController {
  constructor(private readonly bindings: ModelBindingsService) {}

  @Get()
  list() {
    return this.bindings.list();
  }

  /** Effective routing table, including presets with no active binding. */
  @Get('resolved')
  resolved() {
    return this.bindings.resolved();
  }

  @Post()
  create(
    @CurrentUser() user: AuthUser,
    @Body(zodBody(createBindingSchema)) dto: CreateBindingDto,
  ) {
    return this.bindings.create(user, dto);
  }

  @Patch(':id')
  update(
    @CurrentUser() user: AuthUser,
    @Param('id') id: string,
    @Body(zodBody(updateBindingSchema)) dto: UpdateBindingDto,
  ) {
    return this.bindings.update(user, id, dto);
  }

  @Delete(':id')
  remove(@CurrentUser() user: AuthUser, @Param('id') id: string) {
    return this.bindings.remove(user, id);
  }
}
