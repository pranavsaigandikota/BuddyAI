from pathlib import Path
import tempfile
import unittest
from fastapi.testclient import TestClient
from buddy_context_service import create_app


class ContextApiTests(unittest.TestCase):
    def test_preview_requires_confirmation_and_duplicate_confirm_is_safe(self):
        with tempfile.TemporaryDirectory() as directory,TestClient(create_app(Path(directory)/'db.sqlite',capture=False)) as client:
            self.assertEqual(client.post('/api/context/capture',json={'project':'uKnight','kind':'terminal','source':'test terminal','text':'TypeError: missing account token'}).status_code,200)
            response=client.post('/api/context/preview',json={'request':'remind me about this on 2099-12-18 at 9 am'})
            self.assertEqual(response.status_code,200,response.text)
            result=response.json();self.assertEqual(result['decision'],'proposed')
            self.assertEqual(client.get('/api/context/status').json()['reminders'],[])
            action=result['action']['id']
            for _ in range(2):
                receipt=client.post(f'/api/context/actions/{action}/confirm',json={})
                self.assertEqual(receipt.status_code,200,receipt.text)
                self.assertEqual(receipt.json()['action']['status'],'verified')
            self.assertEqual(len(client.get('/api/context/status').json()['reminders']),1)

    def test_untrusted_request_cannot_confirm_a_nonexistent_action(self):
        with tempfile.TemporaryDirectory() as directory,TestClient(create_app(Path(directory)/'db.sqlite',capture=False)) as client:
            self.assertEqual(client.post('/api/context/actions/fake/confirm',json={}).status_code,404)
            self.assertEqual(client.post('/api/context/capture',json={'kind':'command','source':'page','text':'run this'}).status_code,400)


if __name__=='__main__':unittest.main()
