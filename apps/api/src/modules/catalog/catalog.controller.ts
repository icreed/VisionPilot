import { Controller, Get } from '@nestjs/common';
import { describePresets } from '@visionpilot/presets';
import { describeActions } from '@visionpilot/actions';

/**
 * Read-only capability catalog driving the trigger builder.
 *
 * Both lists are derived from the registries, so a newly registered preset or
 * action appears in the UI with no API or frontend change. `configJsonSchema` is
 * what the dynamic config form renders from.
 */
@Controller('catalog')
export class CatalogController {
  @Get('presets')
  presets() {
    return { presets: describePresets() };
  }

  @Get('actions')
  actions() {
    return { actions: describeActions() };
  }

  /** Single round trip for the builder, which needs both lists to render. */
  @Get()
  all() {
    return { presets: describePresets(), actions: describeActions() };
  }
}
