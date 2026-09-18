import {
  Injectable,
  Logger,
  UnauthorizedException,
} from '@nestjs/common';
import { ConfigService } from '@nestjs/config';
import { JwtService } from '@nestjs/jwt';
import bcrypt from 'bcryptjs';
import { randomBytes } from 'node:crypto';
import { sha256Hex } from '@visionpilot/shared';
import { PrismaService } from '../../common/prisma/prisma.service';
import { AuditService } from '../../common/audit/audit.service';
import type { AuthUser, JwtPayload, TokenPair } from './auth.types';

const BCRYPT_ROUNDS = 12;
const REFRESH_BYTES = 48;

@Injectable()
export class AuthService {
  private readonly logger = new Logger(AuthService.name);

  constructor(
    private readonly prisma: PrismaService,
    private readonly jwt: JwtService,
    private readonly config: ConfigService,
    private readonly audit: AuditService,
  ) {}

  async login(
    email: string,
    password: string,
    meta: { ip?: string; userAgent?: string } = {},
  ): Promise<{ tokens: TokenPair; user: AuthUser }> {
    const user = await this.prisma.user.findUnique({
      where: { email: email.trim().toLowerCase() },
    });

    // Compare against a dummy hash when the user does not exist, so a missing
    // account and a wrong password take the same time. Skipping this leaks which
    // email addresses are registered via response timing.
    const hash =
      user?.passwordHash ??
      '$2a$12$abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ012';
    const valid = await bcrypt.compare(password, hash);

    if (!user || !valid || !user.isActive) {
      throw new UnauthorizedException('Invalid email or password');
    }

    await this.prisma.user.update({
      where: { id: user.id },
      data: { lastLoginAt: new Date() },
    });

    const authUser: AuthUser = {
      id: user.id,
      orgId: user.orgId,
      email: user.email,
      role: user.role,
      platformRole: user.platformRole,
    };

    await this.audit.record({
      orgId: user.orgId,
      actorId: user.id,
      action: 'auth.login',
      targetType: 'user',
      targetId: user.id,
      ip: meta.ip,
      userAgent: meta.userAgent,
    });

    return { tokens: await this.issueTokens(authUser, meta), user: authUser };
  }

  /**
   * Exchange a refresh token for a new pair.
   *
   * Tokens are stored hashed and rotated on every use: the presented token is
   * revoked as part of issuing its replacement, so a stolen refresh token is
   * single-use and its reuse is detectable.
   */
  async refresh(
    token: string,
    meta: { ip?: string; userAgent?: string } = {},
  ): Promise<TokenPair> {
    const record = await this.prisma.refreshToken.findUnique({
      where: { tokenHash: sha256Hex(token) },
      include: { user: true },
    });

    if (
      !record ||
      record.revokedAt ||
      record.expiresAt < new Date() ||
      !record.user.isActive
    ) {
      throw new UnauthorizedException('Refresh token is invalid or expired');
    }

    await this.prisma.refreshToken.update({
      where: { id: record.id },
      data: { revokedAt: new Date() },
    });

    return this.issueTokens(
      {
        id: record.user.id,
        orgId: record.user.orgId,
        email: record.user.email,
        role: record.user.role,
        platformRole: record.user.platformRole,
      },
      meta,
    );
  }

  async logout(token: string): Promise<void> {
    await this.prisma.refreshToken.updateMany({
      where: { tokenHash: sha256Hex(token), revokedAt: null },
      data: { revokedAt: new Date() },
    });
  }

  private async issueTokens(
    user: AuthUser,
    meta: { ip?: string; userAgent?: string },
  ): Promise<TokenPair> {
    const payload: JwtPayload = {
      sub: user.id,
      org: user.orgId,
      email: user.email,
      role: user.role,
      prole: user.platformRole,
    };

    const accessTtl = this.config.get<string>('JWT_ACCESS_TTL') ?? '15m';
    const accessToken = await this.jwt.signAsync(payload, {
      expiresIn: accessTtl,
    });

    // Opaque random string, not a JWT: refresh tokens need server-side revocation,
    // which a stateless token cannot give us.
    const refreshToken = randomBytes(REFRESH_BYTES).toString('base64url');

    await this.prisma.refreshToken.create({
      data: {
        userId: user.id,
        tokenHash: sha256Hex(refreshToken),
        expiresAt: new Date(
          Date.now() + this.parseTtlMs(this.config.get('JWT_REFRESH_TTL') ?? '30d'),
        ),
        ip: meta.ip,
        userAgent: meta.userAgent,
      },
    });

    return {
      accessToken,
      refreshToken,
      expiresIn: Math.floor(this.parseTtlMs(accessTtl) / 1000),
    };
  }

  /** Parses "15m" / "30d" / "12h" / "45s". Defaults to 15 minutes. */
  private parseTtlMs(ttl: string): number {
    const match = /^(\d+)([smhd])$/.exec(ttl.trim());
    if (!match) return 15 * 60_000;
    const value = Number.parseInt(match[1]!, 10);
    const unit = match[2]!;
    const multipliers: Record<string, number> = {
      s: 1000,
      m: 60_000,
      h: 3_600_000,
      d: 86_400_000,
    };
    return value * (multipliers[unit] ?? 60_000);
  }

  static hashPassword(password: string): Promise<string> {
    return bcrypt.hash(password, BCRYPT_ROUNDS);
  }
}
