import { PrismaClient } from '../generated/client';

export * from '../generated/client';

/**
 * Single client per process. Next.js dev server hot-reloads modules, which would
 * otherwise leak a new pool on every reload and exhaust Postgres connections.
 */
const globalForPrisma = globalThis as unknown as { prisma?: PrismaClient };

export const prisma: PrismaClient =
  globalForPrisma.prisma ??
  new PrismaClient({
    log:
      process.env.NODE_ENV === 'development'
        ? ['warn', 'error']
        : ['error'],
  });

if (process.env.NODE_ENV !== 'production') {
  globalForPrisma.prisma = prisma;
}
