;; Pure JSON identity transform. Input and output use the same memory region.
(module
  (memory (export "memory") 8 256)
  (func (export "alloc") (param i32) (result i32) i32.const 0)
  (func (export "process") (param $ptr i32) (param $len i32) (result i64)
    local.get $ptr
    i64.extend_i32_u
    i64.const 32
    i64.shl
    local.get $len
    i64.extend_i32_u
    i64.or))
