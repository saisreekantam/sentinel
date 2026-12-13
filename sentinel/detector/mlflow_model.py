"""MLflow pyfunc wrapper, so the registry holds a loadable model, not a bare file."""

from __future__ import annotations

import mlflow.pyfunc


class DetectorModel(mlflow.pyfunc.PythonModel):
    def load_context(self, context):
        import joblib
        self.detector = joblib.load(context.artifacts["detector"])

    def predict(self, context, model_input, params=None):
        """model_input: engineered rows (ts, service, *features) → per-service scores."""
        return self.detector.service_scores(model_input)
