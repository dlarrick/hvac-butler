/**
 * HVAC Butler Lovelace Dashboard Card
 *
 * Registers `custom:hvac-butler-card` — space-scoped activity timeline of
 * daily plans and intraday evaluations with full AI context detail modal.
 */

import './hvac-butler-card';
import type { HomeAssistant } from './types';
import { isButlerSensorEntity } from './utils/ha';

export * from './types';

window.customCards = window.customCards || [];
window.customCards.push({
  type: 'hvac-butler-card',
  name: 'HVAC Butler Activity Card',
  description:
    'Space-scoped timeline of HVAC Butler daily plans and intraday evaluations with full AI commentary and schedule diffs.',
  preview: true,
  getEntitySuggestion: (hass: HomeAssistant | undefined, entityId: string) => {
    const attrs = hass?.states?.[entityId]?.attributes;
    if (!isButlerSensorEntity(entityId, attrs)) {
      return null;
    }
    return {
      config: {
        type: 'custom:hvac-butler-card',
        entity: entityId
      }
    };
  }
});
