import type { NextConfig } from 'next';

const config: NextConfig = {
  reactStrictMode: true,
  // The monorepo hoists workspace packages, so Next must be told to transpile the
  // ones it imports directly from source rather than from a build output.
  transpilePackages: ['@visionpilot/shared'],
  images: {
    // Event thumbnails are short-lived signed URLs from S3/R2. Next's optimiser would
    // cache them past their expiry and serve broken images, so they render as plain
    // <img> and this stays unconfigured deliberately.
    unoptimized: true,
  },
};

export default config;
