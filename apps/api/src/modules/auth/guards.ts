import {
  CanActivate,
  ExecutionContext,
  ForbiddenException,
  Injectable,
} from '@nestjs/common';
import { Reflector } from '@nestjs/core';
import { AuthGuard } from '@nestjs/passport';
import type { UserRole } from '@visionpilot/db';
import type { AuthUser } from './auth.types';
import { IS_PUBLIC_KEY, PLATFORM_ADMIN_KEY, ROLES_KEY } from './decorators';

/** Global JWT guard. Routes opt out with @Public(). */
@Injectable()
export class JwtAuthGuard extends AuthGuard('jwt') {
  constructor(private readonly reflector: Reflector) {
    super();
  }

  canActivate(context: ExecutionContext) {
    const isPublic = this.reflector.getAllAndOverride<boolean>(IS_PUBLIC_KEY, [
      context.getHandler(),
      context.getClass(),
    ]);
    if (isPublic) return true;
    return super.canActivate(context);
  }
}

/** Enforces @Roles() and @PlatformAdminOnly(). */
@Injectable()
export class RolesGuard implements CanActivate {
  constructor(private readonly reflector: Reflector) {}

  canActivate(context: ExecutionContext): boolean {
    const handler = [context.getHandler(), context.getClass()];

    const platformOnly = this.reflector.getAllAndOverride<boolean>(
      PLATFORM_ADMIN_KEY,
      handler,
    );
    const required = this.reflector.getAllAndOverride<UserRole[]>(
      ROLES_KEY,
      handler,
    );

    if (!platformOnly && (!required || required.length === 0)) return true;

    const request = context.switchToHttp().getRequest<{ user?: AuthUser }>();
    const user = request.user;
    if (!user) throw new ForbiddenException('Not authenticated');

    if (platformOnly && user.platformRole !== 'PLATFORM_ADMIN') {
      throw new ForbiddenException('Platform administrator access required');
    }

    if (required?.length) {
      // OWNER is a superset of ADMIN; treating them separately would mean writing
      // @Roles('ADMIN', 'OWNER') on every admin route and eventually forgetting one.
      const effective: UserRole[] =
        user.role === 'OWNER' ? ['OWNER', 'ADMIN', 'MEMBER'] : [user.role];
      if (!required.some((r) => effective.includes(r))) {
        throw new ForbiddenException(
          `Requires one of: ${required.join(', ')}`,
        );
      }
    }

    return true;
  }
}
