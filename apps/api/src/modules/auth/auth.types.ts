import type { PlatformRole, UserRole } from '@visionpilot/db';

/** Identity attached to every authenticated request. */
export interface AuthUser {
  id: string;
  orgId: string;
  email: string;
  role: UserRole;
  platformRole: PlatformRole;
}

export interface JwtPayload {
  sub: string;
  org: string;
  email: string;
  role: UserRole;
  prole: PlatformRole;
}

export interface TokenPair {
  accessToken: string;
  refreshToken: string;
  expiresIn: number;
}
