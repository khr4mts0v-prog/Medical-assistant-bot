declare module 'node:test' {
  export function test(name: string, fn: () => void | Promise<void>): void;
  export function describe(name: string, fn: () => void): void;
  export const it: ((name: string, fn: () => void | Promise<void>) => void) & { skip?: (name: string, fn: () => void) => void };
  export function before(fn: () => void): void;
  export function after(fn: () => void): void;
}

declare module 'node:assert' {
  export function strictEqual(actual: unknown, expected: unknown, message?: string): void;
  export function notStrictEqual(actual: unknown, expected: unknown, message?: string): void;
  export function deepEqual(actual: unknown, expected: unknown, message?: string): void;
  export function ok(value: unknown, message?: string): void;
  export function throws(fn: () => unknown, message?: string): void;
  export function doesNotThrow(fn: () => unknown, message?: string): void;
}
