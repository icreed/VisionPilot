import { Body, Controller, Get, Ip, Post, Req } from '@nestjs/common';
import type { Request } from 'express';
import { z } from 'zod';
import { zodBody } from '../../common/zod-validation.pipe';
import { AuthService } from './auth.service';
import { CurrentUser, Public } from './decorators';
import type { AuthUser } from './auth.types';

const loginSchema = z.object({
  email: z.string().email(),
  password: z.string().min(1),
});

const refreshSchema = z.object({
  refreshToken: z.string().min(1),
});

@Controller('auth')
export class AuthController {
  constructor(private readonly auth: AuthService) {}

  @Public()
  @Post('login')
  async login(
    @Body(zodBody(loginSchema)) body: z.infer<typeof loginSchema>,
    @Ip() ip: string,
    @Req() req: Request,
  ) {
    const result = await this.auth.login(body.email, body.password, {
      ip,
      userAgent: req.headers['user-agent'],
    });
    return { ...result.tokens, user: result.user };
  }

  @Public()
  @Post('refresh')
  async refresh(
    @Body(zodBody(refreshSchema)) body: z.infer<typeof refreshSchema>,
    @Ip() ip: string,
    @Req() req: Request,
  ) {
    return this.auth.refresh(body.refreshToken, {
      ip,
      userAgent: req.headers['user-agent'],
    });
  }

  @Public()
  @Post('logout')
  async logout(@Body(zodBody(refreshSchema)) body: z.infer<typeof refreshSchema>) {
    await this.auth.logout(body.refreshToken);
    return { ok: true };
  }

  @Get('me')
  me(@CurrentUser() user: AuthUser) {
    return user;
  }
}
