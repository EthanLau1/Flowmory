# Sample Application: Calculator Service
# This is a sample project for verifying Flowmory tool integration and memory handoff.

def add(a: float, b: float) -> float:
    """Add two numbers."""
    return a + b

def subtract(a: float, b: float) -> float:
    """Subtract b from a."""
    return a - b

def multiply(a: float, b: float) -> float:
    """Multiply two numbers."""
    return a * b

def divide(a: float, b: float) -> float:
    """Divide a by b safely."""
    if b == 0:
        raise ValueError("Cannot divide by zero")
    return a / b
