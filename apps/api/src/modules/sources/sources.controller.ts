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
import { CurrentUser, Roles } from '../auth/decorators';
import type { AuthUser } from '../auth/auth.types';
import { SourcesService } from './sources.service';
import {
  createSourceSchema,
  createZoneSchema,
  updateSourceSchema,
  updateZoneSchema,
  type CreateSourceDto,
  type CreateZoneDto,
  type UpdateSourceDto,
  type UpdateZoneDto,
} from './sources.dto';

@Controller('sources')
export class SourcesController {
  constructor(private readonly sources: SourcesService) {}

  @Get()
  list(@CurrentUser() user: AuthUser) {
    return this.sources.list(user);
  }

  @Get(':id')
  get(@CurrentUser() user: AuthUser, @Param('id') id: string) {
    return this.sources.get(user, id);
  }

  // Adding a camera has cost and privacy implications, so it is not a MEMBER action.
  @Roles('ADMIN')
  @Post()
  create(
    @CurrentUser() user: AuthUser,
    @Body(zodBody(createSourceSchema)) dto: CreateSourceDto,
  ) {
    return this.sources.create(user, dto);
  }

  @Roles('ADMIN')
  @Patch(':id')
  update(
    @CurrentUser() user: AuthUser,
    @Param('id') id: string,
    @Body(zodBody(updateSourceSchema)) dto: UpdateSourceDto,
  ) {
    return this.sources.update(user, id, dto);
  }

  @Roles('ADMIN')
  @Delete(':id')
  remove(@CurrentUser() user: AuthUser, @Param('id') id: string) {
    return this.sources.remove(user, id);
  }

  // ---------------- zones ----------------

  @Roles('ADMIN')
  @Post(':id/zones')
  createZone(
    @CurrentUser() user: AuthUser,
    @Param('id') sourceId: string,
    @Body(zodBody(createZoneSchema)) dto: CreateZoneDto,
  ) {
    return this.sources.createZone(user, sourceId, dto);
  }

  @Roles('ADMIN')
  @Patch(':id/zones/:zoneId')
  updateZone(
    @CurrentUser() user: AuthUser,
    @Param('id') sourceId: string,
    @Param('zoneId') zoneId: string,
    @Body(zodBody(updateZoneSchema)) dto: UpdateZoneDto,
  ) {
    return this.sources.updateZone(user, sourceId, zoneId, dto);
  }

  @Roles('ADMIN')
  @Delete(':id/zones/:zoneId')
  removeZone(
    @CurrentUser() user: AuthUser,
    @Param('id') sourceId: string,
    @Param('zoneId') zoneId: string,
  ) {
    return this.sources.removeZone(user, sourceId, zoneId);
  }
}
