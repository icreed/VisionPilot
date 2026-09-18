import { Body, Controller, Get, Param, Post, Query } from '@nestjs/common';
import { zodBody, ZodValidationPipe } from '../../common/zod-validation.pipe';
import { CurrentUser } from '../auth/decorators';
import type { AuthUser } from '../auth/auth.types';
import { EventsService } from './events.service';
import {
  listEventsSchema,
  submitFeedbackSchema,
  type ListEventsDto,
  type SubmitFeedbackDto,
} from './events.dto';

@Controller('events')
export class EventsController {
  constructor(private readonly events: EventsService) {}

  @Get()
  list(
    @CurrentUser() user: AuthUser,
    @Query(new ZodValidationPipe(listEventsSchema)) query: ListEventsDto,
  ) {
    return this.events.list(user, query);
  }

  @Get('stats')
  stats(@CurrentUser() user: AuthUser, @Query('days') days?: string) {
    const parsed = days ? Number.parseInt(days, 10) : 7;
    return this.events.stats(
      user,
      Number.isFinite(parsed) ? Math.min(Math.max(parsed, 1), 90) : 7,
    );
  }

  @Get(':id')
  get(@CurrentUser() user: AuthUser, @Param('id') id: string) {
    return this.events.get(user, id);
  }

  @Post(':id/feedback')
  submitFeedback(
    @CurrentUser() user: AuthUser,
    @Param('id') id: string,
    @Body(zodBody(submitFeedbackSchema)) dto: SubmitFeedbackDto,
  ) {
    return this.events.submitFeedback(user, id, dto);
  }
}
