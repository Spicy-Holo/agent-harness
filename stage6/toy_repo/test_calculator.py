from calculator import add, subtract, multiply, divide

TESTS = [
    ("add-1", lambda: add(2, 3) == 5),
    ("add-2", lambda: add(-1, 1) == 0),
    ("subtract-1", lambda: subtract(5, 3) == 2),
    ("subtract-2", lambda: subtract(0, 7) == -7),
    ("multiply", lambda: multiply(4, 3) == 12),
    ("divide-1", lambda: divide(10, 2) == 5),
    ("divide-2", lambda: divide(7, 2) == 3.5),
]

if __name__ == "__main__":
    failed = 0
    for name, fn in TESTS:
        try:
            assert fn(), "断言失败"
            print(f"PASS {name}")
        except Exception as e:
            failed += 1
            print(f"FAIL {name}: {e}")
    print(f"\n{len(TESTS) - failed}/{len(TESTS)} passed")
    raise SystemExit(1 if failed else 0)
