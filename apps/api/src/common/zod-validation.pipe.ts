import {
  ArgumentMetadata,
  BadRequestException,
  Injectable,
  PipeTransform,
} from '@nestjs/common';
import { ZodError, type ZodTypeAny } from 'zod';

/**
 * Zod validation for request bodies.
 *
 * Zod rather than class-validator because preset and action config schemas are
 * already Zod — one validation vocabulary across the registries, the API, and the
 * JSON Schema the web form is generated from.
 */
@Injectable()
export class ZodValidationPipe implements PipeTransform {
  constructor(private readonly schema: ZodTypeAny) {}

  transform(value: unknown, _metadata: ArgumentMetadata): unknown {
    try {
      return this.schema.parse(value);
    } catch (error) {
      if (error instanceof ZodError) {
        throw new BadRequestException({
          message: 'Validation failed',
          // Field-keyed so the web form can attach each message to its input.
          errors: error.issues.map((issue) => ({
            field: issue.path.join('.') || '(root)',
            message: issue.message,
          })),
        });
      }
      throw error;
    }
  }
}

/** Shorthand: `@Body(zodBody(schema))`. */
export function zodBody(schema: ZodTypeAny): ZodValidationPipe {
  return new ZodValidationPipe(schema);
}
