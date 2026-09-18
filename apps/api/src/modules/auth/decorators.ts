import {
  createParamDecorator,
  ExecutionContext,
  SetMetadata,
} from '@nestjs/common';
import type { UserRole } from '@visionpilot/db';
import type { AuthUser } from './auth.types';

export const IS_PUBLIC_KEY = 'vp:isPublic';
export const ROLES_KEY = 'vp:roles';
export const PLATFORM_ADMIN_KEY = 'vp:platformAdmin';

/** Opt a route out of JWT auth. The guard is global, so this is the only escape. */
export const Public = () => SetMetadata(IS_PUBLIC_KEY, true);

/** Restrict to tenant roles. OWNER implicitly satisfies ADMIN. */
export const Roles = (...roles: UserRole[]) => SetMetadata(ROLES_KEY, roles);

/**
 * Platform staff only. Separate from tenant roles on purpose: a customer's ADMIN
 * must never be able to reach model bindings.
 */
export const PlatformAdminOnly = () => SetMetadata(PLATFORM_ADMIN_KEY, true);

export const CurrentUser = createParamDecorator(
  (data: keyof AuthUser | undefined, ctx: ExecutionContext) => {
    const request = ctx.switchToHttp().getRequest<{ user?: AuthUser }>();
    const user = request.user;
    if (!user) return undefined;
    return data ? user[data] : user;
  },
);
