import React, { useEffect, useState } from 'react';
import axios from 'axios';
import { Loader2 } from 'lucide-react';
import { Tabs, TabsContent, TabsList, TabsTrigger } from '../../../components/ui/tabs';
import IssueCertificate from '../../../components/certificates/IssueCertificate';
import IssuedCertificates from '../../../components/certificates/IssuedCertificates';
import { apiErrorText } from '../../../components/certificates/apiErrorText';

/** Reception: issue certificates, consents and forms on the hospital letterhead. */
export default function CertificatesPage() {
  const [options, setOptions] = useState(null);
  const [error, setError] = useState('');
  const [tab, setTab] = useState('issue');
  // `run` remounts the form, so each certificate starts clean or from a copy.
  const [form, setForm] = useState({ run: 0, start: null });

  useEffect(() => {
    axios.get('/api/certificates/options')
      .then((res) => setOptions(res.data))
      .catch((err) => setError(apiErrorText(err, 'Could not load the certificates.')));
  }, []);

  const startForm = (start) => setForm((f) => ({ run: f.run + 1, start }));

  return (
    <div className="space-y-4">
      <div>
        <h1 className="text-2xl font-bold text-gray-900">Certificates</h1>
        <p className="text-sm text-gray-600">Issue certificates, consents and forms on the hospital letterhead.</p>
      </div>
      {error && <p role="alert" className="text-sm text-red-700">{error}</p>}
      {!options && !error && <Loader2 className="h-6 w-6 animate-spin text-gray-400" aria-label="Loading" />}
      {options && (
        <Tabs value={tab} onValueChange={setTab}>
          <TabsList>
            <TabsTrigger value="issue">Issue</TabsTrigger>
            <TabsTrigger value="issued">Issued</TabsTrigger>
          </TabsList>
          {/* Stays mounted so a half-filled form survives a look at the register. */}
          <TabsContent value="issue" forceMount hidden={tab !== 'issue'} className="mt-4">
            <IssueCertificate key={form.run} options={options} start={form.start}
              onIssued={() => { startForm(null); setTab('issued'); }} />
          </TabsContent>
          <TabsContent value="issued" className="mt-4">
            <IssuedCertificates types={options.types} onCopy={(c) => { startForm(c); setTab('issue'); }} />
          </TabsContent>
        </Tabs>
      )}
    </div>
  );
}
