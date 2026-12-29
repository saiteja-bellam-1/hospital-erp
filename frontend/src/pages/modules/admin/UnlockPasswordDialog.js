import React, { useEffect, useState } from 'react';
import axios from 'axios';
import { Lock } from 'lucide-react';
import { Button } from '../../../components/ui/button';
import { Input } from '../../../components/ui/input';
import { Label } from '../../../components/ui/label';
import { Dialog, DialogContent, DialogHeader, DialogTitle } from '../../../components/ui/dialog';
import { useToast } from '../../../hooks/use-toast';
import { errorDetail } from '../../../utils/apiErrors';

/** Super admin only: set the one password that unlocks any user from the sign-in page. */
const UnlockPasswordDialog = ({ open, onOpenChange }) => {
  const { toast } = useToast();
  const [isSet, setIsSet] = useState(null);
  const [currentPassword, setCurrentPassword] = useState('');
  const [unlockPassword, setUnlockPassword] = useState('');
  const [confirmPassword, setConfirmPassword] = useState('');
  const [error, setError] = useState('');
  const [saving, setSaving] = useState(false);

  useEffect(() => {
    setCurrentPassword('');
    setUnlockPassword('');
    setConfirmPassword('');
    setError('');
    setIsSet(null);
    if (!open) return;
    axios.get('/api/auth/unlock-password')
      .then((r) => setIsSet(r.data.is_set))
      .catch((err) => setError(errorDetail(err, 'Could not check the unlock password')));
  }, [open]);

  const mismatch = confirmPassword && unlockPassword !== confirmPassword;
  const valid = currentPassword && unlockPassword.length >= 8 && unlockPassword === confirmPassword;

  const submit = async (e) => {
    e.preventDefault();
    if (!valid || saving) return;
    setSaving(true);
    setError('');
    try {
      await axios.put('/api/auth/unlock-password', {
        current_password: currentPassword,
        unlock_password: unlockPassword,
      });
      toast({ title: 'Success', description: 'Unlock password saved' });
      onOpenChange(false);
    } catch (err) {
      setError(errorDetail(err, 'Could not save the unlock password'));
    } finally {
      setSaving(false);
    }
  };

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent className="max-w-md max-h-[90vh] overflow-y-auto">
        <DialogHeader>
          <DialogTitle className="flex items-center gap-2">
            <Lock className="h-5 w-5" /> Unlock Password
          </DialogTitle>
        </DialogHeader>
        <p className="text-sm text-gray-600">
          One password that unlocks any user, or sets a new password for them, from
          &quot;Forgot password?&quot; on the sign-in page. It does not work on your own super admin
          account. Anyone who knows it can reset any other user, so keep it private.
        </p>
        {isSet !== null && (
          <p className={`text-sm font-medium ${isSet ? 'text-green-700' : 'text-amber-700'}`}>
            {isSet ? 'An unlock password is set. Saving replaces it.' : 'No unlock password is set yet.'}
          </p>
        )}
        <form onSubmit={submit} className="space-y-4">
          <div className="space-y-1.5">
            <Label htmlFor="up-current">Your sign-in password</Label>
            <Input id="up-current" type="password" value={currentPassword} autoComplete="current-password"
              onChange={(e) => setCurrentPassword(e.target.value)} />
          </div>
          <div className="space-y-1.5">
            <Label htmlFor="up-new">Unlock password</Label>
            <Input id="up-new" type="password" value={unlockPassword} autoComplete="new-password"
              placeholder="Minimum 8 characters"
              onChange={(e) => setUnlockPassword(e.target.value)} />
          </div>
          <div className="space-y-1.5">
            <Label htmlFor="up-confirm">Confirm unlock password</Label>
            <Input id="up-confirm" type="password" value={confirmPassword} autoComplete="new-password"
              onChange={(e) => setConfirmPassword(e.target.value)} />
            {mismatch && <p className="text-xs text-red-500">Passwords do not match</p>}
          </div>
          {error && (
            <p role="alert" className="rounded border border-red-200 bg-red-50 p-2 text-sm text-red-700">{error}</p>
          )}
          <div className="flex justify-end gap-2">
            <Button type="button" variant="outline" onClick={() => onOpenChange(false)}>Cancel</Button>
            <Button type="submit" disabled={!valid || saving}>{saving ? 'Saving...' : 'Save'}</Button>
          </div>
        </form>
      </DialogContent>
    </Dialog>
  );
};

export default UnlockPasswordDialog;
