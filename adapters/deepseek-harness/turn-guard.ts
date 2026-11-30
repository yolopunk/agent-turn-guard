/**
 * Source alias kept for existing local Cordis compositions.
 *
 * DSH loads the dependency-free ESM implementation in `index.js`. Keeping a
 * typed source path here avoids breaking profiles that reference the old TS
 * adapter while the installable package exposes one implementation.
 */
// @ts-nocheck
export { Config, apply, inject, name } from './index.js'
