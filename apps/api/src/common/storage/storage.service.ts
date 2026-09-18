import { Injectable, Logger } from '@nestjs/common';
import { ConfigService } from '@nestjs/config';
import {
  DeleteObjectsCommand,
  GetObjectCommand,
  PutObjectCommand,
  S3Client,
} from '@aws-sdk/client-s3';
import { getSignedUrl } from '@aws-sdk/s3-request-presigner';
import { SIGNED_URL_TTL_SECONDS } from '@visionpilot/shared';

/**
 * Media storage. S3-compatible so local dev uses MinIO and production uses
 * Cloudflare R2 unchanged — R2 specifically because video egress on S3 would
 * dominate the hosting bill.
 */
@Injectable()
export class StorageService {
  private readonly logger = new Logger(StorageService.name);
  private readonly client: S3Client;
  private readonly bucket: string;

  constructor(private readonly config: ConfigService) {
    this.bucket = config.getOrThrow<string>('S3_BUCKET');
    this.client = new S3Client({
      endpoint: config.getOrThrow<string>('S3_ENDPOINT'),
      region: config.get<string>('S3_REGION') ?? 'auto',
      // MinIO needs path-style; R2 and S3 accept it.
      forcePathStyle: config.get<boolean>('S3_FORCE_PATH_STYLE') ?? true,
      credentials: {
        accessKeyId: config.getOrThrow<string>('S3_ACCESS_KEY_ID'),
        secretAccessKey: config.getOrThrow<string>('S3_SECRET_ACCESS_KEY'),
      },
    });
  }

  /**
   * Time-limited read URL.
   *
   * Clips show the inside of someone's premises, so they are never served from a
   * public bucket — every read is a fresh signature with a five-minute life. The
   * cost is that URLs cannot be cached or emailed as permanent links; notifications
   * therefore link to the app, which re-signs on demand.
   */
  async signedGetUrl(
    key: string,
    ttlSeconds = SIGNED_URL_TTL_SECONDS,
  ): Promise<string> {
    return getSignedUrl(
      this.client,
      new GetObjectCommand({ Bucket: this.bucket, Key: key }),
      { expiresIn: ttlSeconds },
    );
  }

  /** Presigned PUT, so connectors and workers upload directly without proxying. */
  async signedPutUrl(
    key: string,
    contentType: string,
    ttlSeconds = SIGNED_URL_TTL_SECONDS,
  ): Promise<string> {
    return getSignedUrl(
      this.client,
      new PutObjectCommand({
        Bucket: this.bucket,
        Key: key,
        ContentType: contentType,
      }),
      { expiresIn: ttlSeconds },
    );
  }

  async putObject(
    key: string,
    body: Buffer,
    contentType: string,
  ): Promise<void> {
    await this.client.send(
      new PutObjectCommand({
        Bucket: this.bucket,
        Key: key,
        Body: body,
        ContentType: contentType,
      }),
    );
  }

  /** Batch delete for the retention reaper. S3 caps each call at 1000 keys. */
  async deleteObjects(keys: string[]): Promise<number> {
    if (keys.length === 0) return 0;
    let deleted = 0;

    for (let i = 0; i < keys.length; i += 1000) {
      const batch = keys.slice(i, i + 1000);
      try {
        const result = await this.client.send(
          new DeleteObjectsCommand({
            Bucket: this.bucket,
            Delete: { Objects: batch.map((Key) => ({ Key })), Quiet: true },
          }),
        );
        deleted += batch.length - (result.Errors?.length ?? 0);
        if (result.Errors?.length) {
          this.logger.warn(
            `${result.Errors.length} object(s) failed to delete; retention reaper will retry`,
          );
        }
      } catch (error) {
        this.logger.error(
          `Batch delete failed: ${error instanceof Error ? error.message : error}`,
        );
      }
    }
    return deleted;
  }
}
