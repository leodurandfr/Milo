<template>
  <div v-press class="shortcut-tile" @click="$emit('click')">
    <div class="tile-cover">
      <LikedCover v-if="liked" />
      <LazyImage v-else :src="image || ''" :fallback="musicPlaceholder" :alt="title" lazy class="tile-image" />
    </div>
    <p class="tile-name" :class="isMobile ? 'heading-5' : 'heading-4'">{{ title }}</p>
  </div>
</template>

<script setup>
import LikedCover from '@/components/audio/LikedCover.vue';
import LazyImage from '@/components/ui/LazyImage.vue';
import { musicPlaceholder } from '@/constants/placeholders';
import { useIsMobile } from '@/composables/useIsMobile';

defineProps({
  title: {
    type: String,
    required: true,
  },
  image: {
    type: String,
    default: '',
  },
  // The Liked Songs tile: its cover in place of the image.
  liked: {
    type: Boolean,
    default: false,
  },
});

defineEmits(['click']);

const { isMobile } = useIsMobile();
</script>

<style scoped>
.shortcut-tile {
  display: flex;
  align-items: center;
  gap: var(--space-03);
  min-width: 0;
  padding-right: var(--space-03);
  border-radius: var(--radius-02);
  background: var(--color-surface);
  overflow: hidden;
  cursor: pointer;
}

.tile-cover {
  width: 64px;
  height: 64px;
  flex-shrink: 0;
  background: var(--color-surface-glass);
}

@media (max-aspect-ratio: 4/3) and (max-width: 1023px) {
  .tile-cover {
    width: 48px;
    height: 48px;
  }
}

.tile-image {
  width: 100%;
  height: 100%;
}

.tile-name {
  margin: 0;
  min-width: 0;
  color: var(--color-text);
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
  text-wrap: balance;
}

/* Beside the column the player narrows (AudioSourceLayout), the name is broken
   at the width it has with the player there, whether it is or not: its lines
   stay the same when the player comes and goes, instead of re-wrapping under
   the eye as the column changes width. That width, from the layout's own
   variables: the screen less the frame's gutters and the player's place, half
   of it less the grid's gap, less the cover, the tile's gap and its padding
   (212 px on the kiosk). Without the player the name leaves the rest of the
   tile empty. Not on a phone, where the player is a bar and the column keeps
   its width. 100vw counts a scrollbar the layout does not: exact on the kiosk,
   which hides them, and a scrollbar wider in a desktop browser that shows one. */
@media not ((max-aspect-ratio: 4/3) and (max-width: 1023px)) {
  .tile-name {
    max-width: calc((100vw - 2 * var(--layout-gutter, 0px) - var(--audio-player-wrapper-width, 0px) - var(--space-02)) / 2 - 64px - 2 * var(--space-03));
  }
}
</style>
