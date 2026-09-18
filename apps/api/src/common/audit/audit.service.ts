import { Injectable, Logger } from '@nestjs/common';
import type { Prisma } from '@visionpilot/db';
import { PrismaService } from '../prisma/prisma.service';

export interface AuditEntry {
  orgId?: string | null;
  actorId?: string | null;
  /** Dotted verb, e.g. "trigger.updated", "model_binding.activated". */
  action: string;
  targetType: string;
  targetId?: string | null;
  metadata?: Prisma.InputJsonValue;
  ip?: string | null;
  userAgent?: string | null;
}

/**
 * Append-only audit trail.
 *
 * Required evidence for two things: who authorised a HIGH_CONSEQUENCE action, and a
 * tenant demonstrating recording-consent compliance. There is deliberately no
 * update or delete path.
 */
@Injectable()
export class AuditService {
  private readonly logger = new Logger(AuditService.name);

  constructor(private readonly prisma: PrismaService) {}

  /**
   * Never throws. An audit write failing must not roll back the operation it is
   * describing — losing the log line is bad, failing a lockdown confirmation
   * because of it is worse. Failures are logged loudly for alerting.
   */
  async record(entry: AuditEntry): Promise<void> {
    try {
      await this.prisma.auditLog.create({
        data: {
          orgId: entry.orgId ?? null,
          actorId: entry.actorId ?? null,
          action: entry.action,
          targetType: entry.targetType,
          targetId: entry.targetId ?? null,
          metadata: entry.metadata ?? {},
          ip: entry.ip ?? null,
          userAgent: entry.userAgent ?? null,
        },
      });
    } catch (error) {
      this.logger.error(
        `AUDIT WRITE FAILED action=${entry.action} target=${entry.targetType}:${entry.targetId} — ${
          error instanceof Error ? error.message : error
        }`,
      );
    }
  }
}
