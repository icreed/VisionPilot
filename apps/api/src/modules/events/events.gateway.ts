import { Logger } from '@nestjs/common';
import { JwtService } from '@nestjs/jwt';
import { ConfigService } from '@nestjs/config';
import {
  OnGatewayConnection,
  OnGatewayDisconnect,
  WebSocketGateway,
  WebSocketServer,
} from '@nestjs/websockets';
import type { Server, Socket } from 'socket.io';
import type { JwtPayload } from '../auth/auth.types';

export interface LiveEventPayload {
  id: string;
  status: string;
  summary: string;
  confidence: number;
  capturedAt: string;
  sourceId: string;
  sourceName: string;
  triggerId: string;
  triggerName: string;
  presetId: string;
}

/**
 * Live event feed.
 *
 * Sockets join a room named after their organisation, and broadcasts are addressed to
 * that room. Tenant isolation is therefore structural rather than filtered per
 * message — there is no code path that can emit one tenant's event into another
 * tenant's socket.
 */
@WebSocketGateway({
  namespace: '/live',
  cors: { origin: true, credentials: true },
})
export class EventsGateway implements OnGatewayConnection, OnGatewayDisconnect {
  private readonly logger = new Logger(EventsGateway.name);

  @WebSocketServer()
  server!: Server;

  constructor(
    private readonly jwt: JwtService,
    private readonly config: ConfigService,
  ) {}

  /**
   * Authenticate on connect. The global HTTP JwtAuthGuard does not cover WebSocket
   * handshakes, so without this the feed would be open to anyone who knew the URL.
   */
  async handleConnection(client: Socket): Promise<void> {
    try {
      const token =
        (client.handshake.auth?.token as string | undefined) ??
        this.bearerFrom(client.handshake.headers.authorization);

      if (!token) {
        client.disconnect(true);
        return;
      }

      const payload = await this.jwt.verifyAsync<JwtPayload>(token, {
        secret: this.config.getOrThrow<string>('JWT_SECRET'),
      });

      client.data.orgId = payload.org;
      client.data.userId = payload.sub;
      await client.join(this.room(payload.org));
    } catch {
      // Never explain why: an unauthenticated socket gets no oracle.
      client.disconnect(true);
    }
  }

  handleDisconnect(client: Socket): void {
    this.logger.debug(`Socket ${client.id} disconnected`);
  }

  emitEvent(orgId: string, payload: LiveEventPayload): void {
    this.server?.to(this.room(orgId)).emit('event.created', payload);
  }

  emitClipReady(orgId: string, eventId: string): void {
    this.server?.to(this.room(orgId)).emit('event.clip_ready', { eventId });
  }

  emitSourceStatus(
    orgId: string,
    payload: { sourceId: string; status: string; error?: string | null },
  ): void {
    this.server?.to(this.room(orgId)).emit('source.status', payload);
  }

  private room(orgId: string): string {
    return `org:${orgId}`;
  }

  private bearerFrom(header?: string): string | undefined {
    if (!header?.startsWith('Bearer ')) return undefined;
    return header.slice(7);
  }
}
