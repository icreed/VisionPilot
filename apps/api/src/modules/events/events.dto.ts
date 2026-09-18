import { z } from 'zod';

export const listEventsSchema = z.object({
  sourceId: z.string().optional(),
  triggerId: z.string().optional(),
  status: z
    .enum(['CANDIDATE', 'CONFIRMED', 'SUPPRESSED', 'DISMISSED'])
    .optional(),
  since: z.string().datetime().optional(),
  minConfidence: z.coerce.number().min(0).max(1).optional(),
  /** Capped: each item costs a signed-URL round trip. */
  limit: z.coerce.number().int().min(1).max(100).default(25),
  cursor: z.string().optional(),
});
export type ListEventsDto = z.infer<typeof listEventsSchema>;

export const submitFeedbackSchema = z.object({
  verdict: z.enum(['TRUE_POSITIVE', 'FALSE_POSITIVE', 'UNSURE']),
  note: z.string().max(1000).optional(),
});
export type SubmitFeedbackDto = z.infer<typeof submitFeedbackSchema>;
